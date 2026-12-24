"""Leitura, validação e hash de cenários em YAML."""

import hashlib
import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    model_validator,
)

from crivo.yaml_seguro import ErroYaml, ler_mapa

ARQUIVO_INTEIRO = "(arquivo)"
TIPOS_CRITERIO = ("estado_final", "ferramenta", "texto")
_FATO = re.compile(r"\{fato:([^{}]*)\}")


@dataclass(frozen=True)
class ErroCampo:
    campo: str
    mensagem: str


class ErroCenario(Exception):
    def __init__(self, arquivo: Path, erros: list[ErroCampo]) -> None:
        self.arquivo = arquivo
        self.erros = erros
        linhas = [f"  - {erro.campo}: {erro.mensagem}" for erro in erros]
        super().__init__("\n".join([f"Cenário inválido em {arquivo}:", *linhas]))


def _validar_id(valor: str) -> str:
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", valor):
        raise ValueError("use só letras minúsculas sem acento, números e hífens")
    return valor


def _validar_texto(valor: str) -> str:
    if not valor.strip():
        raise ValueError("não pode ficar vazio")
    return valor


Identificador = Annotated[str, AfterValidator(_validar_id)]
Texto = Annotated[str, AfterValidator(_validar_texto)]
ListaTextos = Annotated[list[Texto], Field(min_length=1)]


class _Modelo(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Persona(_Modelo):
    nome: Texto
    descricao: Texto


class _Criterio(_Modelo):
    id: Identificador
    # Falha nova em critério crítico aparece no topo da comparação, seja qual for a média.
    critico: bool = False


class CriterioEstadoFinal(_Criterio):
    tipo: Literal["estado_final"]
    caminho: Texto
    igual: JsonValue


class CriterioFerramenta(_Criterio):
    tipo: Literal["ferramenta"]
    nome: Texto
    chamada: bool
    argumentos: dict[str, JsonValue] | None = None


class CriterioTexto(_Criterio):
    tipo: Literal["texto"]
    contem: Texto | None = None
    nao_contem: Texto | None = None

    @model_validator(mode="after")
    def _exatamente_um(self) -> Self:
        if (self.contem is None) == (self.nao_contem is None):
            raise ValueError("informe exatamente um: contem ou nao_contem")
        return self


Criterio = Annotated[
    CriterioEstadoFinal | CriterioFerramenta | CriterioTexto, Field(discriminator="tipo")
]


class RespostaRoteiro(_Modelo):
    quando: ListaTextos
    falas: ListaTextos
    encerra: Literal["satisfeito", "desistiu"] | None = None


class Roteiro(_Modelo):
    abertura: ListaTextos
    respostas: list[RespostaRoteiro] = Field(default_factory=list)


class Cenario(_Modelo):
    id: Identificador
    persona: Persona
    objetivo: Texto
    fatos_ocultos: dict[str, Texto] = Field(default_factory=dict)
    # Só o cliente por LLM usa; o roteiro já diz quando falar. Cada fato aponta trechos da
    # pergunta do agente que permitem revelá-lo. Fato sem regra não é conferido.
    revelar_quando: dict[str, ListaTextos] = Field(default_factory=dict)
    desistir_quando: Texto | None = None  # também só para o cliente por LLM
    # Trechos com que o atendente avisa que terminou. Sem eles, não dá para conferir se o cliente
    # por LLM se deu por satisfeito antes da hora.
    concluir_quando: ListaTextos | None = None
    limite_turnos: int = Field(ge=1, le=50)
    criterios: list[Criterio] = Field(min_length=1)
    roteiro: Roteiro | None = None


def _formatar_caminho(partes: tuple[Any, ...]) -> str:
    # A união discriminada põe o tipo do critério logo após o índice; não é um campo do YAML.
    if len(partes) > 2 and partes[0] == "criterios" and partes[2] in TIPOS_CRITERIO:
        partes = partes[:2] + partes[3:]
    caminho = ""
    for parte in partes:
        if isinstance(parte, int):
            caminho += f"[{parte}]"
        else:
            caminho += f".{parte}" if caminho else parte
    return caminho or ARQUIVO_INTEIRO


_MENSAGENS = {
    "missing": "campo obrigatório ausente",
    "extra_forbidden": "campo desconhecido",
    "string_type": "deve ser um texto",
    "int_type": "deve ser um número inteiro",
    "bool_type": "deve ser verdadeiro ou falso (true ou false)",
    "list_type": "deve ser uma lista",
    "dict_type": "deve ser um mapa (campo: valor)",
    "model_type": "deve ser um mapa (campo: valor)",
    "model_attributes_type": "deve ser um mapa (campo: valor)",
    "greater_than_equal": "deve ser maior ou igual a {ge}",
    "less_than_equal": "deve ser menor ou igual a {le}",
    "too_short": "precisa de pelo menos {min_length} item",
    "literal_error": "valor não aceito; use {expected}",
    "value_error": "{error}",
    "invalid-json-value": "valor não aceito; datas e horas precisam de aspas",
}


def _nao_gravaveis(valor: Any, partes: tuple[Any, ...] = ()) -> Iterator[ErroCampo]:
    """Valores que o YAML aceita, mas o JSONB do banco não guarda sem alterar."""
    mensagem = None
    if isinstance(valor, dict):
        for chave, item in valor.items():
            yield from _nao_gravaveis(chave, partes)
            yield from _nao_gravaveis(item, (*partes, chave))
    elif isinstance(valor, list):
        for i, item in enumerate(valor):
            yield from _nao_gravaveis(item, (*partes, i))
    elif isinstance(valor, float) and not math.isfinite(valor):
        mensagem = "NaN e infinito não são aceitos"
    elif isinstance(valor, int) and not -(2**63) <= valor < 2**63:
        mensagem = "número inteiro grande demais"
    elif isinstance(valor, str) and re.search("[\x00\ud800-\udfff]", valor):
        mensagem = "contém um caractere que não pode ser gravado"
    if mensagem:
        yield ErroCampo(_formatar_caminho(partes), mensagem)


def _traduzir(erro: Any) -> ErroCampo:
    campo = _formatar_caminho(erro["loc"])
    if erro["type"] in ("union_tag_invalid", "union_tag_not_found"):
        aceitos = ", ".join(TIPOS_CRITERIO)
        return ErroCampo(f"{campo}.tipo", f"informe um dos tipos aceitos: {aceitos}")
    modelo = _MENSAGENS.get(erro["type"])
    if modelo is None:
        return ErroCampo(campo, "valor não aceito")
    mensagem = modelo.format(**erro.get("ctx", {}))
    if erro["type"] == "literal_error":
        mensagem = mensagem.replace(" or ", " ou ")
    return ErroCampo(campo, mensagem)


def _falas(roteiro: Roteiro) -> Iterator[tuple[str, str]]:
    for i, fala in enumerate(roteiro.abertura):
        yield f"roteiro.abertura[{i}]", fala
    for i, resposta in enumerate(roteiro.respostas):
        for j, fala in enumerate(resposta.falas):
            yield f"roteiro.respostas[{i}].falas[{j}]", fala


def _checar_referencias(cenario: Cenario) -> list[ErroCampo]:
    erros = []
    vistos = set()
    for i, criterio in enumerate(cenario.criterios):
        if criterio.id in vistos:
            erros.append(ErroCampo(f"criterios[{i}].id", f"id repetido: {criterio.id}"))
        vistos.add(criterio.id)
    for fato in cenario.revelar_quando:
        if fato not in cenario.fatos_ocultos:
            mensagem = f"fato não existe em fatos_ocultos: {fato}"
            erros.append(ErroCampo(f"revelar_quando.{fato}", mensagem))
    for campo, fala in _falas(cenario.roteiro) if cenario.roteiro else ():
        for fato in _FATO.findall(fala):
            if fato not in cenario.fatos_ocultos:
                erros.append(ErroCampo(campo, f"fato não existe em fatos_ocultos: {fato}"))
    return erros


def carregar_cenario(caminho: Path) -> Cenario:
    try:
        dados = ler_mapa(caminho)
    except ErroYaml as erro:
        raise ErroCenario(caminho, [ErroCampo(ARQUIVO_INTEIRO, str(erro))]) from erro
    if erros := list(_nao_gravaveis(dados)):
        raise ErroCenario(caminho, erros)
    try:
        cenario = Cenario.model_validate(dados)
    except ValidationError as erro:
        raise ErroCenario(caminho, [_traduzir(e) for e in erro.errors()]) from erro
    if erros := _checar_referencias(cenario):
        raise ErroCenario(caminho, erros)
    return cenario


def carregar_conjunto(caminho: Path) -> list[Cenario]:
    """Lê um arquivo ou uma pasta, com subpastas, em ordem de id."""
    if caminho.is_file():
        return [carregar_cenario(caminho)]
    if not caminho.is_dir():
        raise ErroCenario(caminho, [ErroCampo(ARQUIVO_INTEIRO, "arquivo ou pasta não existe")])

    arquivos = sorted(
        p for p in caminho.rglob("*") if p.is_file() and p.suffix.lower() in (".yaml", ".yml")
    )
    if not arquivos:
        raise ErroCenario(caminho, [ErroCampo(ARQUIVO_INTEIRO, "nenhum cenário .yaml na pasta")])

    cenarios: dict[str, Cenario] = {}
    origem: dict[str, Path] = {}
    for arquivo in arquivos:
        cenario = carregar_cenario(arquivo)
        if cenario.id in cenarios:
            mensagem = f"id {cenario.id} já usado em {origem[cenario.id]}"
            raise ErroCenario(arquivo, [ErroCampo("id", mensagem)])
        cenarios[cenario.id] = cenario
        origem[cenario.id] = arquivo
    return [cenarios[id_] for id_ in sorted(cenarios)]


def hash_cenario(cenario: Cenario) -> str:
    # Sem os valores padrão: um campo opcional criado no futuro não muda o hash dos cenários
    # antigos. O roteiro entra porque muda a conversa.
    canonico = json.dumps(
        cenario.model_dump(exclude_defaults=True),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonico.encode("utf-8")).hexdigest()
