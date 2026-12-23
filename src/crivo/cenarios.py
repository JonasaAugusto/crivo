"""Leitura, validação e hash de cenários em YAML."""

import hashlib
import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    model_validator,
)

ARQUIVO_INTEIRO = "(arquivo)"
TIPOS_CRITERIO = ("estado_final", "ferramenta", "texto")
LIMITE_BYTES = 128 * 1024
# Nós mais caracteres, com cada alias contado como cópia. Sem aliases, um arquivo dentro do limite
# de bytes não chega aqui.
LIMITE_EXPANDIDO = 2 * LIMITE_BYTES
LIMITE_NIVEIS = 50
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


class CriterioEstadoFinal(_Modelo):
    id: Identificador
    tipo: Literal["estado_final"]
    caminho: Texto
    igual: JsonValue


class CriterioFerramenta(_Modelo):
    id: Identificador
    tipo: Literal["ferramenta"]
    nome: Texto
    chamada: bool
    argumentos: dict[str, JsonValue] | None = None


class CriterioTexto(_Modelo):
    id: Identificador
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
    limite_turnos: int = Field(ge=1, le=50)
    criterios: list[Criterio] = Field(min_length=1)
    roteiro: Roteiro | None = None


class _Carregador(yaml.SafeLoader):
    """SafeLoader que recusa chaves repetidas, que o PyYAML aceitaria em silêncio."""

    def compose_mapping_node(self, anchor: Any) -> yaml.MappingNode:
        no = super().compose_mapping_node(anchor)
        vistas = set()
        for chave, _ in no.value:
            if not isinstance(chave, yaml.ScalarNode):
                continue
            if (chave.tag, chave.value) in vistas:
                raise yaml.constructor.ConstructorError(
                    None, None, f"chave repetida: {chave.value}", chave.start_mark
                )
            vistas.add((chave.tag, chave.value))
        return no


class _ErroLimite(Exception):
    pass


def _medir(no: yaml.Node, medidas: dict[int, tuple[int, int] | None]) -> tuple[int, int]:
    """Tamanho e profundidade do nó com os aliases expandidos, visitando cada nó uma vez.

    O PyYAML compartilha os nós repetidos por aliases, então o custo só explode depois, na
    validação e no hash. Por isso a medida vem antes de construir os valores.
    """
    if id(no) in medidas:
        medida = medidas[id(no)]
        if medida is None:
            raise _ErroLimite("um alias aponta para o trecho que o contém")
        return medida
    medidas[id(no)] = None
    if isinstance(no, yaml.ScalarNode):
        tamanho, niveis = 1 + len(no.value), 1
    else:
        filhos = no.value
        if isinstance(no, yaml.MappingNode):
            filhos = [parte for par in no.value for parte in par]
        tamanho, niveis = 1, 1
        for filho in filhos:
            tamanho_filho, niveis_filho = _medir(filho, medidas)
            tamanho += tamanho_filho
            niveis = max(niveis, niveis_filho + 1)
    if tamanho > LIMITE_EXPANDIDO:
        raise _ErroLimite("os aliases do YAML expandem o conteúdo além do limite")
    if niveis > LIMITE_NIVEIS:
        raise _ErroLimite(f"YAML com níveis demais; o limite é {LIMITE_NIVEIS}")
    medidas[id(no)] = tamanho, niveis
    return tamanho, niveis


def _construir(conteudo: str) -> Any:
    # _Carregador deriva de SafeLoader: não cria objetos Python.
    carregador = _Carregador(conteudo)
    try:
        no = carregador.get_single_node()
        if no is None:
            return None
        _medir(no, {})
        return carregador.construct_document(no)
    finally:
        carregador.dispose()


def _erro_yaml(erro: yaml.YAMLError) -> str:
    marca = getattr(erro, "problem_mark", None)
    problema = getattr(erro, "problem", None) or str(erro)
    if problema.startswith("could not determine a constructor for the tag"):
        problema = "tag não permitida"
    if marca is None:
        return f"YAML inválido: {problema}"
    return f"YAML inválido na linha {marca.line + 1}, coluna {marca.column + 1}: {problema}"


def _ler_yaml(caminho: Path) -> dict[Any, Any]:
    def falha(mensagem: str) -> ErroCenario:
        return ErroCenario(caminho, [ErroCampo(ARQUIVO_INTEIRO, mensagem)])

    try:
        with caminho.open("rb") as arquivo:
            conteudo = arquivo.read(LIMITE_BYTES + 1)
        if len(conteudo) > LIMITE_BYTES:
            raise falha(f"arquivo grande demais; o limite é {LIMITE_BYTES // 1024} KiB")
        texto = conteudo.decode("utf-8-sig")
    except UnicodeDecodeError as erro:
        raise falha("o arquivo precisa estar em UTF-8") from erro
    except OSError as erro:
        raise falha(f"não foi possível ler o arquivo ({erro.strerror})") from erro

    try:
        dados = _construir(texto)
    except yaml.YAMLError as erro:
        raise falha(_erro_yaml(erro)) from erro
    except _ErroLimite as erro:
        raise falha(str(erro)) from erro
    except RecursionError as erro:
        raise falha(f"YAML com níveis demais; o limite é {LIMITE_NIVEIS}") from erro
    except ValueError as erro:  # por exemplo, data impossível sem aspas
        raise falha(f"valor inválido no YAML: {erro}") from erro

    if not isinstance(dados, dict):
        raise falha("a raiz precisa ser um mapa (campo: valor)")
    return dados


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
        return ErroCampo(campo, erro["msg"])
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
    for campo, fala in _falas(cenario.roteiro) if cenario.roteiro else ():
        for fato in _FATO.findall(fala):
            if fato not in cenario.fatos_ocultos:
                erros.append(ErroCampo(campo, f"fato não existe em fatos_ocultos: {fato}"))
    return erros


def carregar_cenario(caminho: Path) -> Cenario:
    dados = _ler_yaml(caminho)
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
