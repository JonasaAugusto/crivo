"""Comparação de A e B e as conversas lado a lado.

O veredito, os números e as frases são os do comando `comparar`. Nada aqui faz conta de acerto.
"""

import json
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter
from sqlalchemy.orm import Session
from starlette.requests import Request
from starlette.responses import Response

from crivo.avisos import escolher_aviso
from crivo.banco.comparacao import ErroComparacao, ErroIncompativel, Origem, carregar
from crivo.banco.consulta import (
    ConversaLida,
    ExecucaoListada,
    Par,
    VereditoLido,
    leitura_pendente,
    ler_execucao,
    ler_par,
)
from crivo.banco.modelos import Lado
from crivo.comparacao import (
    CenarioComparado,
    Comparacao,
    ConversaAvaliada,
    Entrada,
    _aprovada,
    _perda,
    cenarios_comparados,
    comparar,
)
from crivo.painel.app import NaoEncontrado, pagina
from crivo.painel.grafico import desenhar
from crivo.relatorio import (
    AVISO_CRITICAS,
    AVISO_PLANTADO,
    CRITICAS_MOSTRADAS,
    NOTA_DAS_MEDIDAS,
    SEM_NUMEROS,
    TIPOS,
    TITULOS,
    Cabecalho,
    celulas,
    como_ler,
    curto,
    destaques,
    em_ordem,
    frases,
    ler_primeiro,
    montar_cabecalho,
    nome_da_medida,
    numeros,
    perdidas,
    plantada,
    por_que_nao_impede,
    sem_intervalo,
    titulo_das_criticas,
    vezes,
)
from crivo.texto_resumo import _MOTIVOS, _inteiro, _plural

rotas = APIRouter()

_ENCERRAMENTOS = {
    "satisfeito": "o cliente conseguiu o que queria",
    "desistiu": "o cliente desistiu",
    "sem_saida": "o cliente não tinha como avançar",
    "limite_turnos": "a conversa chegou ao limite de turnos",
    "erro_agente": "o agente falhou",
    "erro_simulador": "o cliente simulado falhou",
}
_CRITERIOS = {"estado_final": "estado final", "ferramenta": "ferramenta", "texto": "texto"}
_SITUACOES = {"piorou": "piorou", "igual": "igual", "melhorou": "melhorou", "fora": "fora da conta"}


@dataclass(frozen=True)
class _Pedido:
    """O que o endereço pede, já conferido: as execuções existem."""

    request: Request
    base: uuid.UUID
    nova: uuid.UUID | None
    execucoes: tuple[ExecucaoListada, ...]
    pendente: bool  # ninguém leu as conversas de uma delas
    escondido: bool

    @property
    def agentes(self) -> dict[Lado, str]:
        if self.nova is None:
            return self.execucoes[0].agentes
        return {
            lado: execucao.agentes["A"]
            for lado, execucao in zip(("A", "B"), self.execucoes, strict=True)
            if "A" in execucao.agentes
        }

    @property
    def aviso(self) -> str:
        return escolher_aviso(self.agentes, simulado=self.execucoes[0].modo != "llm")

    def endereco(self, cenario: str | None = None, repeticao: int = 1, *, revelar=None) -> str:
        """Da comparação ou de uma conversa. Quem escolheu ver leva a escolha para os links."""
        campos: dict[str, Any] = {"base": self.base}
        if self.nova is not None:
            campos["nova"] = self.nova
        if cenario is not None:
            campos |= {"cenario": cenario, "repeticao": repeticao}
        if self.pendente if revelar is None else revelar:
            campos["revelar"] = 1
        return f"/comparar{'' if cenario is None else '/cenario'}?{urlencode(campos)}"

    def pagina(self, modelo: str, *, status: int = 200, **dados: Any) -> Response:
        """Todas dizem quais são as versões e trazem o aviso no topo."""
        do_lado = dict(zip(("A", "B"), self.execucoes, strict=False))
        revelar = "?revelar=1" if self.pendente and not self.escondido else ""
        versoes = [
            {
                "lado": lado,
                "agente": curto(agente),
                "execucao": f"/execucoes/{do_lado.get(lado, self.execucoes[0]).id}{revelar}",
            }
            for lado, agente in self.agentes.items()
        ]
        dados = {"voltar": None, "versoes": versoes} | dados
        return pagina(self.request, modelo, status=status, aviso=self.aviso, **dados)


@rotas.get("/comparar")
def comparacao(
    request: Request, base: uuid.UUID, nova: uuid.UUID | None = None, revelar: str = ""
) -> Response:
    with Session(request.app.state.motor) as sessao:
        pedido = _pedir(sessao, request, base, nova, revelar)
        if pedido.escondido:
            return _esconder(pedido, pedido.endereco(revelar=True))
        try:
            origem, entrada = carregar(sessao, base, nova)
        except ErroComparacao as erro:
            return _recusar(pedido, erro)
    calculada = comparar(entrada)
    cabecalho = montar_cabecalho(origem, entrada)
    if not calculada.lados:
        return _incompleta(pedido, cabecalho, calculada)
    return pedido.pagina(
        "comparacoes/comparacao.html",
        **_criticas(pedido, cabecalho, calculada, entrada),
        **_resultado(cabecalho, calculada),
        **_acerto(calculada),
        **_cenarios(pedido, entrada),
        **_medidas(calculada, entrada.moeda),
        como_ler=como_ler(cabecalho, calculada, curto),
    )


@rotas.get("/comparar/cenario")
def conversas(
    request: Request,
    base: uuid.UUID,
    cenario: str,
    repeticao: int,
    nova: uuid.UUID | None = None,
    revelar: str = "",
) -> Response:
    with Session(request.app.state.motor) as sessao:
        pedido = _pedir(sessao, request, base, nova, revelar)
        if pedido.escondido:
            return _esconder(pedido, pedido.endereco(cenario, repeticao, revelar=True))
        try:
            origem, entrada = carregar(sessao, base, nova)
        except ErroComparacao as erro:
            return _recusar(pedido, erro)
        # `ler_par` não confere: uma conversa aberta antes do fim já seria um resultado parcial.
        if len(entrada.conversas) < entrada.total:
            cabecalho = montar_cabecalho(origem, entrada)
            return _incompleta(pedido, cabecalho, comparar(entrada), status=409)
        par = ler_par(sessao, origem, cenario, repeticao)
    if par is None:
        raise NaoEncontrado
    return pedido.pagina(
        "comparacoes/conversas.html",
        voltar=pedido.endereco(),
        par=par,
        repeticoes=[
            (numero, pedido.endereco(cenario, numero)) for numero in range(1, par.repeticoes + 1)
        ],
        criterios=_criterios(par),
        lados=[_conversa(lado, lida, origem) for lado, lida in par.lados.items()],
    )


def _pedir(
    sessao: Session, request: Request, base: uuid.UUID, nova: uuid.UUID | None, revelar: str
) -> _Pedido:
    ids = [base] if nova is None else [base, nova]
    execucoes = [ler_execucao(sessao, id_) for id_ in ids]
    # Antes de ler qualquer resultado, e com as duas execuções quando forem duas.
    pendente = leitura_pendente(sessao, ids)
    existentes = tuple(execucao for execucao in execucoes if execucao is not None)
    if len(existentes) < len(ids):
        raise NaoEncontrado
    return _Pedido(request, base, nova, existentes, pendente, pendente and revelar != "1")


def _esconder(pedido: _Pedido, mostrar: str) -> Response:
    """Nenhum resultado foi lido do banco: não há o que escapar para a página."""
    duas = pedido.nova is not None
    return pedido.pagina("comparacoes/escondida.html", mostrar=mostrar, duas=duas)


def _recusar(pedido: _Pedido, erro: ErroComparacao) -> Response:
    incompativel = isinstance(erro, ErroIncompativel)
    return pedido.pagina(
        "comparacoes/recusada.html",
        status=409,
        diferencas=erro.diferencas if incompativel else (),
        mensagem="" if incompativel else str(erro),
    )


def _incompleta(
    pedido: _Pedido, cabecalho: Cabecalho, calculada: Comparacao, *, status: int = 200
) -> Response:
    return pedido.pagina(
        "comparacoes/incompleta.html", status=status, **_resultado(cabecalho, calculada)
    )


def _criticas(
    pedido: _Pedido, cabecalho: Cabecalho, calculada: Comparacao, entrada: Entrada
) -> dict[str, Any]:
    repeticao = {conversa.id: conversa.repeticao for conversa in entrada.conversas}
    criticas = [
        {
            "tipo": TIPOS[falha.tipo],
            "cenario": curto(falha.cenario),
            "criterio": curto(falha.criterio),
            "vezes": vezes(cabecalho, falha),
            "evidencia": curto(falha.evidencia),
            "repeticao": repeticao[falha.conversa],
            "endereco": pedido.endereco(falha.cenario, repeticao[falha.conversa]),
            "impede": falha.impede,
            "porque": None if falha.impede else por_que_nao_impede(falha),
        }
        for falha in em_ordem(calculada.criticas)
    ]
    return {
        "titulo_criticas": titulo_das_criticas(calculada),
        "ler_primeiro": ler_primeiro(calculada),
        "aviso_criticas": AVISO_CRITICAS,
        "criticas": criticas[:CRITICAS_MOSTRADAS],
        "mais_criticas": criticas[CRITICAS_MOSTRADAS:],
    }


def _resultado(cabecalho: Cabecalho, calculada: Comparacao) -> dict[str, Any]:
    caixas = [AVISO_PLANTADO] if plantada(cabecalho) else []
    return {
        "veredito": calculada.veredito,
        "titulo": TITULOS[calculada.veredito],
        # O começo da frase, até os dois-pontos, é o nome do problema.
        "destaques": [texto.split(": ", 1) for texto in caixas + destaques(calculada)],
        "frases": frases(cabecalho, calculada),
    }


def _acerto(calculada: Comparacao) -> dict[str, Any]:
    regra, principal = calculada.regra, calculada.principal
    return {
        "lados": [
            {
                "lado": lado,
                "aprovadas": f"{_inteiro(deste.aprovadas)} de "
                + _plural(deste.conversas, "conversa", "conversas"),
                "perdidas": perdidas(deste),
            }
            for lado, deste in calculada.lados.items()
        ],
        "numeros": [SEM_NUMEROS] if principal is None else numeros(calculada),
        "grafico": desenhar(principal, None if regra is None else regra.margem_pp),
        "fora": [curto(cenario) for cenario in calculada.fora],
    }


def _cenarios(pedido: _Pedido, entrada: Entrada) -> dict[str, Any]:
    por_lado: dict[tuple[str, Lado], list[ConversaAvaliada]] = defaultdict(list)
    for conversa in entrada.conversas:
        por_lado[conversa.cenario, conversa.lado].append(conversa)

    def linha(comparado: CenarioComparado) -> dict[str, Any]:
        return {
            "nome": curto(comparado.cenario),
            "a": _contagem(por_lado[comparado.cenario, "A"]),
            "b": _contagem(por_lado[comparado.cenario, "B"]),
            "situacao": _SITUACOES[comparado.situacao],
            "repeticao": comparado.repeticao,
            "endereco": pedido.endereco(comparado.cenario, comparado.repeticao),
        }

    todos = cenarios_comparados(entrada)
    return {
        "pioraram": [linha(c) for c in todos if c.situacao == "piorou"],
        "outros": [linha(c) for c in todos if c.situacao != "piorou"],
        "total_cenarios": _plural(len(todos), "cenário", "cenários"),
    }


def _contagem(conversas: Sequence[ConversaAvaliada]) -> str:
    """Quantas passaram, entre as que valem. Porcentagem de três conversas pareceria certeza."""
    valem = [conversa for conversa in conversas if _perda(conversa) is None]
    texto = "nenhuma que valha"
    if valem:
        texto = f"{_inteiro(sum(map(_aprovada, valem)))} de {_inteiro(len(valem))}"
    if perdeu := len(conversas) - len(valem):
        texto += f" ({_plural(perdeu, 'perdida', 'perdidas')})"
    return texto


def _medidas(calculada: Comparacao, moeda: str) -> dict[str, Any]:
    # Custo e latência primeiro; os critérios ficam na ordem do relatório.
    medidas = sorted(calculada.secundarias, key=lambda medida: medida.unidade == "pp")
    return {
        "medidas": [
            (nome_da_medida(medida, curto), celulas(medida, moeda, curto))
            for medida in medidas
            if not sem_intervalo(medida)
        ],
        "sem_numero": [nome_da_medida(m, curto) for m in medidas if sem_intervalo(m)],
        "nota_medidas": NOTA_DAS_MEDIDAS,
    }


def _criterios(par: Par) -> list[dict[str, Any]]:
    """Os que mudaram de A para B primeiro e, entre eles, os críticos."""
    linhas = []
    a, b = par.lados["A"], par.lados["B"]
    for na_a, na_b in zip(a.vereditos, b.vereditos, strict=True):
        linhas.append(
            {
                "nome": na_a.criterio,
                "tipo": _CRITERIOS.get(na_a.tipo, na_a.tipo),
                "critico": na_a.critico,
                "mudou": na_a.resultado != na_b.resultado,
                "lados": [
                    {
                        "lado": lado,
                        "resultado": veredito.resultado,
                        "evidencia": veredito.evidencia,
                        "prova": _prova(lado, conversa, veredito),
                    }
                    for lado, conversa, veredito in (("A", a, na_a), ("B", b, na_b))
                ],
            }
        )
    return sorted(linhas, key=lambda linha: (not linha["mudou"], not linha["critico"]))


def _prova(lado: Lado, conversa: ConversaLida, veredito: VereditoLido) -> tuple[str, str] | None:
    """O lugar da página que justifica o veredito: o id e o nome dele."""
    if veredito.turno is not None:
        return f"{lado}-fala-{veredito.turno}", f"fala {veredito.turno}"
    if conversa.encerramento in ("erro_agente", "erro_simulador"):
        return f"{lado}-fim", "como terminou"
    # Sem avaliação, o estado não prova nada.
    if veredito.tipo == "estado_final" and veredito.resultado != "nao_avaliavel":
        return f"{lado}-estado", "estado final"
    return None


def _conversa(lado: Lado, lida: ConversaLida, origem: Origem) -> dict[str, Any]:
    provas: dict[str, list[VereditoLido]] = defaultdict(list)
    for veredito in lida.vereditos:
        if prova := _prova(lado, lida, veredito):
            provas[prova[0]].append(veredito)
    return {
        "lado": lado,
        "agente": curto(origem.agentes[lado]),
        "encerramento": _ENCERRAMENTOS.get(lida.encerramento, lida.encerramento),
        "erro": lida.erro,
        "provas_fim": provas[f"{lado}-fim"],
        "sinais": None
        if lida.sinais is None
        else [
            {
                "motivo": _MOTIVOS.get(sinal.motivo, sinal.motivo),
                "turno": sinal.turno,
                "existe": 1 <= sinal.turno <= len(lida.turnos),
                "trecho": sinal.trecho,
            }
            for sinal in lida.sinais
        ],
        "falas": [
            {
                "numero": numero,
                "agente": turno.papel == "agente",
                "texto": turno.texto,
                "chamadas": None
                if turno.chamadas is None
                else [(chamada.nome, _json(chamada.argumentos)) for chamada in turno.chamadas],
                "provas": provas[f"{lado}-fala-{numero}"],
            }
            for numero, turno in enumerate(lida.turnos, 1)
        ],
        "estado": None if lida.estado_final is None else _json(lida.estado_final),
        "provas_estado": provas[f"{lado}-estado"],
    }


def _json(valor: Any) -> str:
    return json.dumps(valor, ensure_ascii=False, indent=2)
