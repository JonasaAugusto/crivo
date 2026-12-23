"""Cliente de API de chat compatível com a da OpenAI, como a do Ollama.

Não guarda histórico, não tenta de novo e não registra nada em log: quem chama decide.
"""

import json
import math
import threading
from dataclasses import dataclass, replace
from typing import Any, Literal

from pydantic import SecretStr

from crivo.contratos import Uso
from crivo.rede import Destino, Limites, Politica, enviar_json

MAIOR_INTEIRO = 2**31 - 1  # limite da semente em vários servidores e dos tokens no banco


@dataclass(frozen=True)
class ParametrosLLM:
    modelo: str
    max_entrada: int  # tokens
    max_saida: int  # tokens, com o raciocínio
    contexto: int = 4096  # o padrão do Ollama em placas com menos de 24 GiB
    temperatura: float = 0.7
    raciocinio: str | None = None  # "none" desliga; None não envia o campo
    campo_maximo: Literal["max_completion_tokens", "max_tokens"] = "max_completion_tokens"


@dataclass(frozen=True)
class RespostaLLM:
    texto: str
    uso: Uso
    fim: str | None  # finish_reason
    pediu_ferramenta: bool
    extensao: Any  # campo "crivo" da resposta, fora do padrão da OpenAI


class ErroLLM(Exception):
    """A API respondeu, mas a resposta não serve; ou o pedido nem deveria sair."""

    def __init__(self, mensagem: str, *, passageiro: bool = False, uso: Uso | None = None) -> None:
        super().__init__(mensagem)
        self.passageiro = passageiro
        self.uso = uso


class ClienteLLM:
    def __init__(
        self,
        destino: Destino,
        parametros: ParametrosLLM,
        *,
        politica: Politica,
        prazo: float,
        chave: SecretStr | None = None,
        corte: threading.Event | None = None,
    ) -> None:
        """`destino` é a URL base, como http://localhost:11434/v1."""
        self._destino = replace(destino, caminho=f"{destino.caminho.rstrip('/')}/chat/completions")
        self._parametros = parametros
        self._politica = politica
        self._limites = Limites(prazo)
        self._chave = chave
        self._corte = corte

    def completar(
        self,
        mensagens: list[dict[str, str]],
        *,
        semente: int,
        esquema: dict[str, Any] | None = None,
    ) -> RespostaLLM:
        """Pede a próxima mensagem. Lança ErroLLM ou, se a troca falhar, ErroRede."""
        estimativa = estimar_entrada(mensagens, esquema)
        self._conferir_tamanho(estimativa)
        resposta = enviar_json(
            self._destino,
            self._montar(mensagens, semente, esquema),
            politica=self._politica,
            limites=self._limites,
            chave=self._chave,
            corte=self._corte,
        )
        return self._interpretar(resposta, estimativa)

    def _conferir_tamanho(self, estimativa: int) -> None:
        """Recusa antes de enviar: alguns servidores, como o Ollama, cortam sem avisar."""
        parametros = self._parametros
        if estimativa > parametros.max_entrada:
            raise ErroLLM(
                f"a conversa tem cerca de {estimativa} tokens e passa de `max_entrada`, que é "
                f"{parametros.max_entrada}."
            )
        if estimativa + parametros.max_saida > parametros.contexto:
            raise ErroLLM(
                f"a conversa, com cerca de {estimativa} tokens, e a resposta, com até "
                f"{parametros.max_saida}, não cabem em `contexto`, que é {parametros.contexto}."
            )

    def _montar(
        self, mensagens: list[dict[str, str]], semente: int, esquema: dict[str, Any] | None
    ) -> dict[str, Any]:
        parametros = self._parametros
        pedido: dict[str, Any] = {
            "model": parametros.modelo,
            "messages": mensagens,
            "temperature": parametros.temperatura,
            "seed": semente & MAIOR_INTEIRO,
            parametros.campo_maximo: parametros.max_saida,
            "stream": False,
        }
        if parametros.raciocinio is not None:
            pedido["reasoning_effort"] = parametros.raciocinio
        if esquema is not None:
            pedido["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "resposta", "strict": True, "schema": esquema},
            }
        return pedido

    def _interpretar(self, resposta: Any, estimativa: int) -> RespostaLLM:
        uso = _ler_uso(resposta)
        if uso.tokens_entrada is not None and uso.tokens_entrada * 8 < estimativa:
            raise ErroLLM(
                f"o servidor leu só {uso.tokens_entrada} tokens de cerca de {estimativa}: ele "
                "cortou a conversa. Confira o tamanho do contexto configurado no servidor.",
                uso=uso,
            )
        try:
            escolha = resposta["choices"][0]
            mensagem = escolha["message"]
            texto = mensagem.get("content")
            pediu_ferramenta = bool(mensagem.get("tool_calls") or mensagem.get("function_call"))
            fim = escolha.get("finish_reason")
            valida = isinstance(texto, str | None) and isinstance(fim, str | None)
        except (AttributeError, IndexError, KeyError, TypeError):
            valida = False
        if not valida:
            raise ErroLLM("a resposta não tem o formato da API de chat da OpenAI.", uso=uso)
        if fim == "length":
            raise ErroLLM(
                "a resposta foi cortada ao atingir o máximo de tokens de saída. Use "
                "`raciocinio: none`, se o modelo raciocina antes de responder, ou aumente "
                "`max_saida`.",
                uso=uso,
            )
        texto = texto or ""
        if not texto.strip() and not pediu_ferramenta:
            raise ErroLLM("o modelo devolveu uma resposta vazia.", uso=uso)
        return RespostaLLM(texto, uso, fim, pediu_ferramenta, resposta.get("crivo"))


def estimar_entrada(mensagens: list[dict[str, str]], esquema: dict[str, Any] | None = None) -> int:
    """Estimativa de tokens, de propósito para mais.

    Textos em português medidos com o qwen3.5:9b deram cerca de 3,5 bytes por token; aqui se usam
    2,5, mais 8 tokens por mensagem para as marcações do modelo. Outro modelo pode variar.
    """
    textos = [mensagem["content"] for mensagem in mensagens]
    if esquema is not None:
        textos.append(json.dumps(esquema, ensure_ascii=False))
    # Um emoji partido ao meio, vindo de um agente, não tem forma em UTF-8 e pararia a conta.
    tamanho = sum(len(texto.encode(errors="replace")) for texto in textos)
    return math.ceil(tamanho / 2.5) + 8 * len(mensagens)


def _ler_uso(resposta: Any) -> Uso:
    """O que faltar ou não fizer sentido fica None, que é "não informado", e nunca zero."""
    if not isinstance(resposta, dict):
        return Uso()
    modelo, uso = resposta.get("model"), resposta.get("usage")
    campos = uso if isinstance(uso, dict) else {}
    return Uso(
        modelo if isinstance(modelo, str) and modelo else None,
        _ler_tokens(campos.get("prompt_tokens")),
        _ler_tokens(campos.get("completion_tokens")),
    )


def _ler_tokens(valor: Any) -> int | None:
    return valor if type(valor) is int and 0 <= valor <= MAIOR_INTEIRO else None
