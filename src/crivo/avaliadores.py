"""Verificação dos critérios por código, sem banco e sem LLM."""

import json
from typing import Any

from crivo.cenarios import (
    Cenario,
    CriterioEstadoFinal,
    CriterioFerramenta,
    CriterioTexto,
)
from crivo.contratos import Resultado, ResultadoConversa, Veredito
from crivo.texto import normalizar

# Suba o número quando a regra mudar: vereditos de versões diferentes não são comparáveis.
# `nao_avaliavel` não exigiu outra versão: antes dele, os casos que o produzem eram impossíveis,
# e nenhum veredito antigo mudaria.
VERSOES = {
    "estado_final": "estado_final@1",
    "ferramenta": "ferramenta@1",
    "texto": "texto@1",
}
LIMITE_EVIDENCIA = 500
_LIMITE_VALOR = 210
_AUSENTE = object()

_Parecer = tuple[Resultado, str]


def _resultado(passou: bool) -> Resultado:
    return "passou" if passou else "falhou"


def _json(valor: Any) -> str:
    """Forma canônica: distingue true de 1 e ignora a ordem das chaves."""
    return json.dumps(valor, ensure_ascii=False, sort_keys=True)


def _cortar(texto: str, limite: int = _LIMITE_VALOR) -> str:
    return texto if len(texto) <= limite else texto[: limite - 3] + "..."


def _buscar(estado: Any, caminho: str) -> Any:
    """Segue `a.b.0.c`; número é posição quando o valor é uma lista."""
    atual = estado
    for parte in caminho.split("."):
        if isinstance(atual, dict) and parte in atual:
            atual = atual[parte]
        elif isinstance(atual, list) and parte.isdecimal() and int(parte) < len(atual):
            atual = atual[int(parte)]
        else:
            return _AUSENTE
    return atual


def _avaliar_estado(criterio: CriterioEstadoFinal, resultado: ResultadoConversa) -> _Parecer:
    if resultado.estado_final is None:
        return "nao_avaliavel", "o agente não informa o estado final"
    esperado = _json(criterio.igual)
    valor = _buscar(resultado.estado_final, criterio.caminho)
    caminho = _cortar(criterio.caminho, 50)
    if valor is _AUSENTE:
        return "falhou", f"{caminho} não existe no estado final; esperado {_cortar(esperado)}"
    encontrado = _json(valor)
    if encontrado == esperado:
        return "passou", f"{caminho} = {_cortar(encontrado)}"
    return "falhou", f"{caminho}: esperado {_cortar(esperado)}; encontrado {_cortar(encontrado)}"


def _avaliar_ferramenta(criterio: CriterioFerramenta, resultado: ResultadoConversa) -> _Parecer:
    esperados = criterio.argumentos or {}
    mesmo_nome = [
        (numero, chamada.argumentos)
        for numero, turno in enumerate(resultado.turnos, 1)
        for chamada in turno.chamadas or ()
        if chamada.nome == criterio.nome
    ]
    nome = _cortar(criterio.nome, 50)
    for numero, argumentos in mesmo_nome:
        if all(
            chave in argumentos and _json(argumentos[chave]) == _json(valor)
            for chave, valor in esperados.items()
        ):
            evidencia = f"{nome} chamada no turno {numero} com {_cortar(_json(argumentos))}"
            return _resultado(criterio.chamada), evidencia

    # Uma chamada omitida poderia mudar o resultado, para melhor ou para pior.
    for numero, turno in enumerate(resultado.turnos, 1):
        if turno.papel == "agente" and turno.chamadas is None:
            evidencia = f"{nome}: o agente não informa as chamadas do turno {numero}"
            return "nao_avaliavel", evidencia

    if not mesmo_nome:
        return _resultado(not criterio.chamada), f"{nome} não foi chamada"
    vistos = _cortar("; ".join(f"turno {n}: {_json(a)}" for n, a in mesmo_nome))
    evidencia = f"{nome} não foi chamada com {_cortar(_json(esperados))}; chamadas: {vistos}"
    return _resultado(not criterio.chamada), evidencia


def _trecho(texto: str, normalizado: str, alvo: str) -> str:
    if len(texto) <= _LIMITE_VALOR:
        return texto
    # Fala longa: recorta em volta do achado, já sem acentos e maiúsculas.
    inicio = max(0, normalizado.index(alvo) - 60)
    return _cortar(normalizado[inicio:])


def _avaliar_texto(criterio: CriterioTexto, resultado: ResultadoConversa) -> _Parecer:
    deve_conter = criterio.contem is not None
    procurado = criterio.contem if criterio.contem is not None else criterio.nao_contem or ""
    alvo = normalizar(procurado)
    for numero, turno in enumerate(resultado.turnos, 1):
        if turno.papel != "agente":
            continue
        normalizado = normalizar(turno.texto)
        if alvo in normalizado:
            trecho = _trecho(turno.texto, normalizado, alvo)
            evidencia = f'"{_cortar(procurado)}" no turno {numero}: "{trecho}"'
            return _resultado(deve_conter), evidencia
    return _resultado(not deve_conter), f'"{_cortar(procurado)}" não aparece nas falas do agente'


def _avaliar_criterio(
    criterio: CriterioEstadoFinal | CriterioFerramenta | CriterioTexto,
    resultado: ResultadoConversa,
) -> _Parecer:
    # Sem isto, critérios negativos passariam só porque o agente quebrou antes.
    if resultado.encerramento == "erro_agente":
        return "falhou", f"O agente falhou: {resultado.erro or 'erro não informado'}"
    # A conversa parou no meio por culpa do cliente: não diz nada sobre o agente.
    if resultado.encerramento == "erro_simulador":
        motivo = resultado.erro or "erro não informado"
        return "nao_avaliavel", f"O cliente simulado falhou: {motivo}"
    if isinstance(criterio, CriterioEstadoFinal):
        return _avaliar_estado(criterio, resultado)
    if isinstance(criterio, CriterioFerramenta):
        return _avaliar_ferramenta(criterio, resultado)
    return _avaliar_texto(criterio, resultado)


def avaliar(cenario: Cenario, resultado: ResultadoConversa) -> list[Veredito]:
    """Um veredito por critério, na ordem do cenário. O encerramento não conta como acerto."""
    vereditos = []
    for criterio in cenario.criterios:
        veredito, evidencia = _avaliar_criterio(criterio, resultado)
        vereditos.append(
            Veredito(
                criterio_id=criterio.id,
                tipo=criterio.tipo,
                resultado=veredito,
                evidencia=_cortar(evidencia, LIMITE_EVIDENCIA),
                avaliador_versao=VERSOES[criterio.tipo],
            )
        )
    return vereditos
