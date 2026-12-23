"""Liga o Crivo a um agente que é um serviço, com o contrato de AgenteGerenciado.

A resposta do serviço não é confiável: tudo é conferido, e nada do que veio nela entra nas
mensagens de erro. Um pedido nunca é repetido, porque pode ter efeito colateral no agente.
"""

import threading
from typing import Any

from pydantic import SecretStr

from crivo.adaptadores import ErroConfiguracaoAgente, ErroDoAgente, _conferir_resposta
from crivo.config import ErroConfiguracao, ler_chave
from crivo.config_remota import ConfigAgente, ConfigHttp, ConfigOpenAI, descrever
from crivo.contratos import ChamadaFerramenta, RespostaAgente, Turno, Uso
from crivo.llm import ClienteLLM, ErroLLM
from crivo.rede import Destino, ErroRede, Limites, Politica, conferir_ligacao, enviar_json

VERSAO_PROTOCOLO = 1
LIMITE_TEXTO = 20_000  # caracteres
LIMITE_NIVEIS = 50
LIMITE_MODELO = 200


class _AgenteRemoto[C: ConfigAgente]:
    """Uso por uma única thread; só `matar` pode vir de outra."""

    def __init__(
        self,
        config: C,
        *,
        politica: Politica,
        tempo_turno: float,
        chave: SecretStr | None,
    ) -> None:
        self._config = config
        self._politica = politica
        self._tempo_turno = tempo_turno
        self._chave = chave
        self._corte = threading.Event()

    def iniciar(self) -> None:
        """Confere, a cada conversa, se o destino é permitido e se há quem escute nele.

        Assim, um serviço que caiu para a execução em vez de reprovar as conversas restantes.
        """
        try:
            conferir_ligacao(self._destino(), politica=self._politica)
        except ErroRede as erro:
            mensagem = f"{descrever(self._config)}: {erro}"
        else:
            return
        raise ErroConfiguracaoAgente(mensagem)

    def _destino(self) -> Destino:
        return self._politica.conferir(self._config.url, com_chave=self._chave is not None)

    def matar(self) -> None:
        """Corta o pedido em andamento e os próximos. Vale para sempre."""
        self._corte.set()

    def fechar(self) -> None:
        """Não há o que soltar: cada pedido abre e fecha a própria conexão."""


class AgenteHttp(_AgenteRemoto[ConfigHttp]):
    """Serviço que segue o protocolo HTTP do Crivo: um POST por turno."""

    def abrir(self, conversa_id: str, semente: int) -> "_SessaoHttp":
        return _SessaoHttp(self, conversa_id, semente)

    def _enviar(self, corpo: dict[str, Any]) -> Any:
        return enviar_json(
            self._destino(),
            corpo,
            politica=self._politica,
            limites=Limites(self._tempo_turno),
            chave=self._chave,
            corte=self._corte,
        )


class AgenteOpenAI(_AgenteRemoto[ConfigOpenAI]):
    """API de chat compatível com a da OpenAI. O Crivo envia só mensagens, sem ferramentas."""

    def abrir(self, conversa_id: str, semente: int) -> "_SessaoOpenAI":
        try:
            cliente = ClienteLLM(
                self._destino(),
                self._config.parametros,
                politica=self._politica,
                prazo=self._tempo_turno,
                chave=self._chave,
                corte=self._corte,
            )
        except ErroRede as erro:
            raise ErroDoAgente(str(erro)) from None
        return _SessaoOpenAI(cliente, self._config.instrucoes, semente)


class _Sessao:
    def __init__(self) -> None:
        self._estado: dict[str, Any] | None = None

    def _receber(self, texto: Any, extras: dict[str, Any], uso: Uso | None) -> RespostaAgente:
        """Confere a resposta inteira antes de guardar o estado."""
        if not isinstance(texto, str):
            raise ErroDoAgente("a resposta do agente não tem `texto`, ou ele não é um texto.")
        if len(texto) > LIMITE_TEXTO:
            raise ErroDoAgente(f"o texto do agente passa de {LIMITE_TEXTO} caracteres.")
        estado = extras.get("estado")
        if estado is not None:
            if not isinstance(estado, dict):
                raise ErroDoAgente("`estado`, na resposta do agente, não é um objeto.")
            _conferir_niveis(estado, "estado")
        resposta = _conferir_uso_e_chamadas(texto, _ler_chamadas(extras.get("chamadas")), uso)
        if estado is not None:
            self._estado = estado
        return resposta

    def encerrar(self) -> dict[str, Any] | None:
        """O último estado informado, ou None se o agente nunca o informou."""
        return self._estado


class _SessaoHttp(_Sessao):
    def __init__(self, agente: AgenteHttp, conversa_id: str, semente: int) -> None:
        super().__init__()
        self._agente = agente
        self._conversa_id = conversa_id
        self._semente = semente
        self._turno = 0

    def responder(self, mensagem: str, historico: tuple[Turno, ...]) -> RespostaAgente:
        self._turno += 1
        corpo = {
            "versao": VERSAO_PROTOCOLO,
            "conversa_id": self._conversa_id,
            # Em texto: ela passa de 2^53, e outras linguagens arredondariam o número.
            "semente": str(self._semente),
            "turno": self._turno,
            "mensagem": mensagem,
            "historico": [{"papel": turno.papel, "texto": turno.texto} for turno in historico],
        }
        try:
            dados = self._agente._enviar(corpo)
        except ErroRede as erro:
            raise ErroDoAgente(str(erro)) from None
        if not isinstance(dados, dict):
            raise ErroDoAgente("a resposta do agente não é um objeto JSON.")
        return self._receber(dados.get("texto"), dados, _ler_uso(dados.get("uso")))


class _SessaoOpenAI(_Sessao):
    def __init__(self, cliente: ClienteLLM, instrucoes: str | None, semente: int) -> None:
        super().__init__()
        self._cliente = cliente
        self._inicio = [] if instrucoes is None else [{"role": "system", "content": instrucoes}]
        self._semente = semente
        self._tokens_entrada = 0

    def responder(self, mensagem: str, historico: tuple[Turno, ...]) -> RespostaAgente:
        papeis = {"cliente": "user", "agente": "assistant"}
        mensagens = [
            *self._inicio,
            *({"role": papeis[turno.papel], "content": turno.texto} for turno in historico),
            {"role": "user", "content": mensagem},
        ]
        try:
            resposta = self._cliente.completar(mensagens, semente=self._semente)
        except (ErroRede, ErroLLM) as erro:
            raise ErroDoAgente(str(erro)) from None
        if resposta.pediu_ferramenta:
            raise ErroDoAgente(
                "o agente pediu a execução de uma ferramenta, e o Crivo não executa ferramentas "
                "do agente. Teste o serviço que as executa, e não o modelo direto."
            )
        self._conferir_crescimento(resposta.uso.tokens_entrada)
        extras = {} if resposta.extensao is None else resposta.extensao
        if not isinstance(extras, dict):
            raise ErroDoAgente("`crivo`, na resposta do agente, não é um objeto.")
        return self._receber(resposta.texto, extras, resposta.uso)

    def _conferir_crescimento(self, tokens: int | None) -> None:
        """As mensagens só crescem; se a entrada diminuiu, o servidor cortou o início."""
        if tokens is None:
            return
        if tokens < self._tokens_entrada:
            raise ErroDoAgente(
                f"o servidor leu {tokens} tokens, menos que os {self._tokens_entrada} de um turno "
                "anterior: ele cortou o início da conversa. Confira o contexto dele."
            )
        self._tokens_entrada = tokens


def _ler_chamadas(dados: Any) -> tuple[ChamadaFerramenta, ...] | None:
    """Ausente é "não informado"; lista vazia é "nenhuma"."""
    if dados is None:
        return None
    if not isinstance(dados, list):
        raise ErroDoAgente("`chamadas`, na resposta do agente, não é uma lista.")
    chamadas = []
    for dado in dados:
        campos = dado if isinstance(dado, dict) else {}
        nome, argumentos = campos.get("nome"), campos.get("argumentos")
        if not isinstance(nome, str) or not isinstance(argumentos, dict):
            raise ErroDoAgente(
                "cada item de `chamadas` precisa de `nome`, em texto, e `argumentos`, em objeto."
            )
        _conferir_niveis(argumentos, "chamadas")
        chamadas.append(ChamadaFerramenta(nome, argumentos))
    return tuple(chamadas)


def _conferir_niveis(valor: Any, campo: str) -> None:
    """Sem recursão: um JSON fundo demais esgotaria a pilha mais tarde, ao gravar no banco."""
    nivel = [valor]
    for _ in range(LIMITE_NIVEIS):
        nivel = [
            filho
            for item in nivel
            if isinstance(item, dict | list)
            for filho in (item.values() if isinstance(item, dict) else item)
        ]
        if not nivel:
            return
    raise ErroDoAgente(f"`{campo}`, na resposta do agente, passa de {LIMITE_NIVEIS} níveis.")


def _ler_uso(dados: Any) -> Uso | None:
    if dados is None:
        return None
    if not isinstance(dados, dict):
        raise ErroDoAgente("`uso`, na resposta do agente, não é um objeto.")
    return Uso(dados.get("modelo"), dados.get("tokens_entrada"), dados.get("tokens_saida"))


def _conferir_uso_e_chamadas(
    texto: str, chamadas: tuple[ChamadaFerramenta, ...] | None, uso: Uso | None
) -> RespostaAgente:
    """As mesmas regras do agente em Python, que não conhece chamadas não informadas."""
    try:
        resposta = _conferir_resposta(RespostaAgente(texto, chamadas or (), uso))
    except (TypeError, ValueError) as erro:
        raise ErroDoAgente(f"a resposta do agente não serve: {erro}.") from None
    if uso is not None and uso.modelo is not None and len(uso.modelo) > LIMITE_MODELO:
        raise ErroDoAgente(f"o modelo informado pelo agente passa de {LIMITE_MODELO} caracteres.")
    return RespostaAgente(
        resposta.texto, None if chamadas is None else resposta.chamadas, resposta.uso
    )


def criar_agente_remoto(
    config: ConfigAgente, *, politica: Politica, tempo_turno: float
) -> AgenteHttp | AgenteOpenAI:
    """Lê a chave agora, para que a falta dela apareça antes de qualquer conversa."""
    try:
        chave = None if config.chave_env is None else ler_chave(config.chave_env)
    except ErroConfiguracao as erro:
        raise ErroConfiguracaoAgente(str(erro)) from None
    if isinstance(config, ConfigHttp):
        return AgenteHttp(config, politica=politica, tempo_turno=tempo_turno, chave=chave)
    return AgenteOpenAI(config, politica=politica, tempo_turno=tempo_turno, chave=chave)
