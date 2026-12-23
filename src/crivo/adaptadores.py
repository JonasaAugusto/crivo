"""Liga o Crivo ao agente do usuário: uma função Python comum ou async."""

import asyncio
import importlib
import inspect
import json
from collections.abc import Callable
from typing import Any

from crivo.contratos import (
    ChamadaFerramenta,
    ContextoAgente,
    RespostaAgente,
    Turno,
    Uso,
)
from crivo.dados_pessoais import cortar
from crivo.json_seguro import marcar_nao_finitos

LIMITE_ERRO = 500
MAXIMO_TOKENS = 2**31 - 1  # cabe no INTEGER do PostgreSQL


class ErroConfiguracaoAgente(Exception):
    """A referência ao agente não aponta para uma função utilizável."""


class ErroDoAgente(Exception):
    """Erro ocorrido em outro processo. A mensagem já é a descrição, com o tipo original."""


def descrever_erro(erro: BaseException) -> str:
    """Tipo e mensagem, sem traceback."""
    if isinstance(erro, ErroDoAgente):
        return cortar(str(erro), LIMITE_ERRO)
    try:
        mensagem = str(erro)
    except Exception:
        mensagem = "(mensagem indisponível)"
    return cortar(f"{type(erro).__name__}: {mensagem}", LIMITE_ERRO)


class _TipoSemJson(TypeError):
    pass


def _recusar_tipo(valor: Any) -> Any:
    raise _TipoSemJson(f"há um valor do tipo {type(valor).__name__}")


def _explicar_json(erro: Exception) -> str:
    """O texto original do `json` é em inglês."""
    if isinstance(erro, _TipoSemJson):
        return str(erro)
    if isinstance(erro, RecursionError):
        return "há um valor profundo demais ou que contém a si mesmo"
    if isinstance(erro, TypeError):
        return "há uma chave que não é texto nem número"
    return "há um número que o JSON não representa"


def _copiar_json(valor: Any, onde: str) -> Any:
    """Cópia profunda pela forma JSON: tuplas viram listas e chaves viram textos.

    NaN e infinitos viram uma marca visível: um número ruim não descarta o resto do estado.
    """
    try:
        texto = json.dumps(marcar_nao_finitos(valor), allow_nan=False, default=_recusar_tipo)
        return json.loads(texto)
    except (TypeError, ValueError, RecursionError) as erro:
        raise TypeError(f"{onde} não pode ser convertido em JSON: {_explicar_json(erro)}") from erro


def _conferir_uso(uso: Any) -> Uso | None:
    if uso is None:
        return None
    if not isinstance(uso, Uso):
        raise TypeError(f"uso deve ser Uso, não {type(uso).__name__}")
    if uso.modelo is not None and not isinstance(uso.modelo, str):
        raise TypeError("o modelo de Uso deve ser str")
    for nome in ("tokens_entrada", "tokens_saida"):
        valor = getattr(uso, nome)
        if valor is None:
            continue
        # bool é um int em Python, mas aqui só pode ser engano.
        if isinstance(valor, bool) or not isinstance(valor, int):
            raise TypeError(f"{nome} de Uso deve ser int, não {type(valor).__name__}")
        if not 0 <= valor <= MAXIMO_TOKENS:
            raise ValueError(f"{nome} de Uso deve ficar entre 0 e {MAXIMO_TOKENS}")
    return uso


def _conferir_resposta(retorno: Any) -> RespostaAgente:
    if isinstance(retorno, str):
        return RespostaAgente(retorno)
    if not isinstance(retorno, RespostaAgente):
        tipo = type(retorno).__name__
        raise TypeError(f"o agente deve devolver str ou RespostaAgente, não {tipo}")
    if not isinstance(retorno.texto, str):
        raise TypeError("o texto da RespostaAgente deve ser str")
    chamadas = []
    for chamada in retorno.chamadas:
        if not isinstance(chamada, ChamadaFerramenta):
            raise TypeError("chamadas deve conter só ChamadaFerramenta")
        if not isinstance(chamada.nome, str) or not isinstance(chamada.argumentos, dict):
            raise TypeError("ChamadaFerramenta precisa de nome (str) e argumentos (dict)")
        argumentos = _copiar_json(chamada.argumentos, f"argumentos de {chamada.nome}")
        chamadas.append(ChamadaFerramenta(chamada.nome, argumentos))
    return RespostaAgente(retorno.texto, tuple(chamadas), _conferir_uso(retorno.uso))


async def _aguardar(retorno: Any) -> Any:
    return await retorno


class _SessaoFuncao:
    def __init__(self, funcao: Callable[..., Any], conversa_id: str, semente: int) -> None:
        self._funcao = funcao
        self._conversa_id = conversa_id
        self._semente = semente
        self._estado: dict[str, Any] = {}

    def responder(self, mensagem: str, historico: tuple[Turno, ...]) -> RespostaAgente:
        contexto = ContextoAgente(self._conversa_id, self._semente, historico, self._estado)
        try:
            retorno = self._funcao(mensagem, contexto)
            if inspect.isawaitable(retorno):
                retorno = asyncio.run(_aguardar(retorno))
        except SystemExit as erro:
            # Senão, um sys.exit() no agente encerraria o Crivo, até com código de sucesso.
            raise RuntimeError(f"o agente chamou sys.exit({erro.code!r})") from erro
        return _conferir_resposta(retorno)

    def encerrar(self) -> dict[str, Any]:
        return _copiar_json(self._estado, "o estado do agente")


class AgenteFuncao:
    """Agente no formato `responder(mensagem, contexto) -> str | RespostaAgente`."""

    def __init__(self, funcao: Callable[..., Any]) -> None:
        self._funcao = funcao

    def abrir(self, conversa_id: str, semente: int) -> _SessaoFuncao:
        return _SessaoFuncao(self._funcao, conversa_id, semente)


def carregar_agente(referencia: str) -> AgenteFuncao:
    """Importa `pacote.modulo:funcao`. Executa o código do módulo indicado."""
    modulo_nome, _, atributo = referencia.partition(":")
    if not modulo_nome or not atributo:
        raise ErroConfiguracaoAgente(
            f"Agente inválido: {referencia!r}. Use o formato pacote.modulo:funcao"
        )
    try:
        modulo = importlib.import_module(modulo_nome)
    except (Exception, SystemExit) as erro:
        ausente = erro.name if isinstance(erro, ModuleNotFoundError) else None
        if ausente and (modulo_nome == ausente or modulo_nome.startswith(f"{ausente}.")):
            mensagem = f"Módulo do agente não encontrado: {modulo_nome}"
        else:
            mensagem = f"Falha ao importar {modulo_nome}: {descrever_erro(erro)}"
        raise ErroConfiguracaoAgente(mensagem) from erro
    if not hasattr(modulo, atributo):
        raise ErroConfiguracaoAgente(f"{atributo} não existe no módulo {modulo_nome}")
    funcao = getattr(modulo, atributo)
    if not callable(funcao):
        raise ErroConfiguracaoAgente(f"{referencia} não é uma função")
    return AgenteFuncao(funcao)
