"""Leitura segura de arquivos YAML, com todos os erros em português."""

import re
from pathlib import Path
from typing import Any

import yaml

LIMITE_BYTES = 128 * 1024
# Nós mais caracteres, com cada alias contado como cópia. Sem aliases, um arquivo dentro do limite
# de bytes não chega aqui.
LIMITE_EXPANDIDO = 2 * LIMITE_BYTES
LIMITE_NIVEIS = 50
_LIMITE_TRECHO = 40


class ErroYaml(Exception):
    """A mensagem está pronta para o usuário. O erro original fica só em __cause__."""


# Textos do PyYAML 6.0.5. O que não estiver aqui vira "sintaxe inválida".
_PROBLEMAS = [
    (re.compile(padrao, re.DOTALL), mensagem)
    for padrao, mensagem in (
        (
            r"mapping values are not allowed here",
            "dois-pontos fora do lugar; confira a indentação e use aspas em texto com ': '",
        ),
        (r"could not find expected ':'", "faltou ':' depois do nome do campo"),
        (r"sequence entries are not allowed here", "item de lista ('-') fora do lugar"),
        (r"mapping keys are not allowed here", "chave ('?') fora do lugar"),
        (
            r"found character '\\t' that cannot start any token",
            "tabulação no início do valor ou da linha; use espaços",
        ),
        (
            r"found character (.+) that cannot start any token",
            "o caractere {} não pode iniciar um valor; use aspas",
        ),
        (
            r"found unknown escape character (.+)",
            "escape desconhecido depois de '\\' em texto com aspas duplas: {}",
        ),
        (
            r"expected escape sequence of \d+ hexadecimal numbers, but found (.+)",
            "escape incompleto em texto com aspas duplas; foi encontrado {}",
        ),
        (r"found unexpected end of stream", "aspas abertas e não fechadas"),
        (r"found unexpected document separator", "aspas não fechadas antes do fim do documento"),
        (r"found undefined alias (.+)", "o alias {} não foi definido"),
        (r"second occurrence", "âncora repetida"),
        (r"but found another document", "o arquivo tem mais de um documento; deixe só um"),
        (
            r"expected ',' or '\]', but got (.+)",
            "lista sem fechar: era esperado ',' ou ']', mas foi encontrado {}",
        ),
        (
            r"expected ',' or '\}', but got (.+)",
            "mapa sem fechar: era esperado ',' ou '}}', mas foi encontrado {}",
        ),
        (
            r"expected <block end>, but found (.+)",
            "indentação ou estrutura incorreta; foi encontrado {}",
        ),
        (r"expected the node content, but found (.+)", "faltou um valor; foi encontrado {}"),
        (
            r"expected '<document start>', but found (.+)",
            "conteúdo fora do documento; foi encontrado {}",
        ),
        (
            r"expected alphabetic or numeric character, but found (.+)",
            "nome de âncora, alias ou diretiva inválido; foi encontrado {}",
        ),
        (
            r"expected (?:chomping or indentation indicators|a comment or a line break), "
            r"but found (.+)",
            "conteúdo inesperado no fim da linha: {}",
        ),
        (r"could not determine a constructor for the tag .+", "tag não permitida"),
        (r"found undefined tag handle (.+)", "prefixo de tag não definido: {}"),
        (r"found unhashable key", "uma lista ou um mapa não pode ser nome de campo"),
        (
            r"expected a mapping (?:or list of mappings )?for merging, but found .+",
            "'<<' só aceita um mapa ou uma lista de mapas",
        ),
    )
]
# Nomes internos do PyYAML que aparecem no lugar do trecho encontrado.
_ELEMENTOS = {
    r"'\x00'": "o fim do arquivo",
    "'<stream end>'": "o fim do arquivo",
    "'<document start>'": "o início de outro documento",
    "'<document end>'": "o fim do documento",
    "'<block sequence start>'": "o início de uma lista",
    "'<block mapping start>'": "o início de um mapa",
    "'<block end>'": "o fim do bloco",
    "'<scalar>'": "um texto",
    "'<alias>'": "um alias",
    "'<anchor>'": "uma âncora",
    "'<tag>'": "uma tag",
    "'<directive>'": "uma diretiva",
}


class _Carregador(yaml.SafeLoader):
    """SafeLoader que recusa chaves repetidas, que o PyYAML aceitaria em silêncio."""

    def compose_mapping_node(self, anchor: Any) -> yaml.MappingNode:
        no = super().compose_mapping_node(anchor)
        vistas = set()
        for chave, _ in no.value:
            if not isinstance(chave, yaml.ScalarNode):
                continue
            if (chave.tag, chave.value) in vistas:
                raise ErroYaml(_com_posicao(f"chave repetida: {chave.value}", chave.start_mark))
            vistas.add((chave.tag, chave.value))
        return no


def _medir(no: yaml.Node, medidas: dict[int, tuple[int, int] | None]) -> tuple[int, int]:
    """Tamanho e profundidade do nó com os aliases expandidos, visitando cada nó uma vez.

    O PyYAML compartilha os nós repetidos por aliases, então o custo só explode depois, na
    validação e no hash. Por isso a medida vem antes de construir os valores.
    """
    if id(no) in medidas:
        medida = medidas[id(no)]
        if medida is None:
            raise ErroYaml("um alias aponta para o trecho que o contém")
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
        raise ErroYaml("os aliases do YAML expandem o conteúdo além do limite")
    if niveis > LIMITE_NIVEIS:
        raise ErroYaml(f"YAML com níveis demais; o limite é {LIMITE_NIVEIS}")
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


def _com_posicao(problema: str, marca: yaml.Mark | None) -> str:
    if marca is None:
        return f"YAML inválido: {problema}"
    return f"YAML inválido na linha {marca.line + 1}, coluna {marca.column + 1}: {problema}"


def _encontrado(trecho: str) -> str:
    # O PyYAML já aplicou repr ao trecho, então os caracteres de controle chegam escapados.
    if trecho in _ELEMENTOS:
        return _ELEMENTOS[trecho]
    return trecho if len(trecho) <= _LIMITE_TRECHO else f"{trecho[:_LIMITE_TRECHO]}..."


def _traduzir(problema: str | None) -> str:
    for padrao, mensagem in _PROBLEMAS:
        if achado := padrao.fullmatch(problema or ""):
            return mensagem.format(*map(_encontrado, achado.groups()))
    return "sintaxe inválida"


def _erro_yaml(erro: yaml.YAMLError, texto: str) -> str:
    if isinstance(erro, yaml.reader.ReaderError):
        antes = texto[: erro.position]
        linha, coluna = antes.count("\n") + 1, len(antes) - antes.rfind("\n")
        caractere = repr(texto[erro.position])
        return f"YAML inválido na linha {linha}, coluna {coluna}: caractere proibido {caractere}"
    return _com_posicao(
        _traduzir(getattr(erro, "problem", None)), getattr(erro, "problem_mark", None)
    )


def _ler_texto(caminho: Path) -> str:
    try:
        with caminho.open("rb") as arquivo:
            conteudo = arquivo.read(LIMITE_BYTES + 1)
    except FileNotFoundError as erro:
        raise ErroYaml("o arquivo não existe") from erro
    except PermissionError as erro:
        raise ErroYaml("sem permissão para ler o arquivo") from erro
    except OSError as erro:
        raise ErroYaml("não foi possível ler o arquivo") from erro
    if len(conteudo) > LIMITE_BYTES:
        raise ErroYaml(f"arquivo grande demais; o limite é {LIMITE_BYTES // 1024} KiB")
    try:
        return conteudo.decode("utf-8-sig")
    except UnicodeDecodeError as erro:
        raise ErroYaml("o arquivo precisa estar em UTF-8") from erro


def ler_mapa(caminho: Path) -> dict[Any, Any]:
    texto = _ler_texto(caminho)
    try:
        dados = _construir(texto)
    except yaml.YAMLError as erro:
        raise ErroYaml(_erro_yaml(erro, texto)) from erro
    except RecursionError as erro:
        raise ErroYaml(f"YAML com níveis demais; o limite é {LIMITE_NIVEIS}") from erro
    except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError) as erro:
        # O PyYAML não trata valores impossíveis, como a data 2026-13-45 ou `!!bool talvez`.
        raise ErroYaml("valor inválido no YAML; confira datas, números e tags") from erro

    if not isinstance(dados, dict):
        raise ErroYaml("a raiz precisa ser um mapa (campo: valor)")
    return dados
