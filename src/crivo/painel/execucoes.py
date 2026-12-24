"""Lista de execuções, progresso e página de cada uma. Só lê: iniciar e retomar são da CLI."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Header
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as EsperaEsgotada
from sqlalchemy.orm import Session
from starlette.requests import Request
from starlette.responses import Response

from crivo.avisos import AVISO, escolher_aviso
from crivo.banco.conexao import ErroBanco
from crivo.banco.consulta import ExecucaoListada, ler_execucao, listar_execucoes
from crivo.banco.leitura import _limpar
from crivo.banco.resumo import Resumo, resumir
from crivo.painel.app import NaoEncontrado, pagina
from crivo.texto_resumo import _ESTADOS, _andamento, _gasto, _inteiro, _uma_linha

rotas = APIRouter()

SEM_AVANCO = timedelta(minutes=5)
_AVISO_LISTA = (
    "As execuções marcadas como simuladas verificam a plataforma e não medem qualidade de LLM."
)
_QUEDAS = (ErroBanco, OperationalError, InterfaceError, EsperaEsgotada)
DoHtmx = Annotated[str | None, Header(alias="HX-Request")]


@rotas.get("/")
def lista(request: Request, pagina: int = 1) -> Response:
    return _lista(request, "execucoes/lista.html", pagina)


@rotas.get("/lista")
def linhas(request: Request, pagina: int = 1, hx_request: DoHtmx = None) -> Response:
    try:
        return _lista(request, "execucoes/linhas.html", pagina)
    except _QUEDAS:
        if not hx_request:
            raise
        return _queda(request)


@rotas.get("/execucoes/{id}")
def execucao(request: Request, id: uuid.UUID) -> Response:
    with Session(request.app.state.motor) as sessao:
        lida = _ler(sessao, id)
        resumo = _resumir(sessao, id)
    return pagina(
        request,
        "execucoes/execucao.html",
        aviso=_aviso(lida),
        e=_linha(lida),
        **_progresso(lida, resumo, ao_vivo=False),
    )


@rotas.get("/execucoes/{id}/progresso")
def progresso(
    request: Request, id: uuid.UUID, visto: str = "", queda: str = "", hx_request: DoHtmx = None
) -> Response:
    """`visto` é o que a tela já mostra: sem novidade, 204, e o leitor de tela não repete nada."""
    try:
        with Session(request.app.state.motor) as sessao:
            lida = _ler(sessao, id)
            if visto == _visto(lida) and not queda:
                return Response(status_code=204)
            resumo = _resumir(sessao, id)
    except _QUEDAS:
        if not hx_request:
            raise
        return _queda(request)
    return pagina(
        request,
        "execucoes/progresso.html",
        e=_linha(lida),
        **_progresso(lida, resumo, ao_vivo=True),
    )


def _ler(sessao: Session, id: uuid.UUID) -> ExecucaoListada:
    lida = ler_execucao(sessao, id)
    if lida is None:
        raise NaoEncontrado
    return lida


def _resumir(sessao: Session, id: uuid.UUID) -> Resumo:
    resumo = resumir(sessao, id)
    if resumo is None:
        raise NaoEncontrado
    return resumo


def _queda(request: Request) -> Response:
    """Só o recado troca: o último andamento lido fica na tela, e ela continua perguntando."""
    resposta = pagina(request, "execucoes/queda.html")
    # Com status de erro, o htmx não trocaria nada e a tela pareceria em dia.
    resposta.headers["HX-Retarget"] = "#queda"
    resposta.headers["HX-Reswap"] = "outerHTML"
    return resposta


def _lista(request: Request, modelo: str, numero: int) -> Response:
    with Session(request.app.state.motor) as sessao:
        lidas, continua = listar_execucoes(sessao, numero)
    if not lidas and numero != 1:
        raise NaoEncontrado
    linhas = [_linha(lida) for lida in lidas]
    rodando = [linha for linha in linhas if linha["estado"] == "rodando"]
    intervalo = None
    if rodando:
        # Uma que ficou para trás depois de uma queda não prende a tela no ritmo rápido.
        intervalo = "30s" if all(linha["parada_desde"] for linha in rodando) else "5s"
    return pagina(
        request,
        modelo,
        aviso=_AVISO_LISTA if any(linha["simulada"] for linha in linhas) else None,
        linhas=linhas,
        numero=numero,
        continua=continua,
        intervalo=intervalo,
    )


def _aviso(lida: ExecucaoListada) -> str:
    return escolher_aviso(lida.agentes, simulado=lida.modo != "llm")


def _linha(lida: ExecucaoListada) -> dict[str, Any]:
    """O que qualquer tela pode mostrar de uma execução. Nada aqui diz como ela se saiu."""
    curto = str(lida.id)[:8]
    return {
        "id": str(lida.id),
        "curto": curto,
        "nome": _uma_linha(_limpar(lida.rotulo or "")) or f"Execução {curto}",
        "criada_em": _data(lida.criada_em),
        "criada_iso": lida.criada_em.isoformat(),
        "agentes": lida.agentes,
        "cliente": "LLM" if lida.modo == "llm" else "roteiro, sem LLM",
        "simulada": _aviso(lida) == AVISO,
        "estado": lida.estado,
        "estado_texto": _ESTADOS.get(lida.estado, lida.estado),
        "motivo": lida.motivo,
        "total": lida.total,
        "concluidas": lida.concluidas,
        "conta": f"{_inteiro(lida.concluidas)} de {_inteiro(lida.total)}",
        "completa": lida.completa,
        "parada_desde": _parada_desde(lida),
    }


def _progresso(lida: ExecucaoListada, resumo: Resumo, *, ao_vivo: bool) -> dict[str, Any]:
    """Do resumo saem só andamento, pares e gasto. `ao_vivo` pede o link para a página nova."""
    pares = None
    if resumo.pares is not None and resumo.pares_completos is not None:
        pares = f"{_inteiro(resumo.pares_completos)} de {_inteiro(resumo.pares)}"
    return {
        "andamento": _andamento(resumo),
        "pares": pares,
        "gasto": _gasto(resumo),
        "visto": _visto(lida),
        "ao_vivo": ao_vivo,
    }


def _visto(lida: ExecucaoListada) -> str:
    parada = "parada" if _parada_desde(lida) else "anda"
    return f"{lida.estado}-{lida.concluidas}-{lida.total}-{parada}"


def _parada_desde(lida: ExecucaoListada) -> str | None:
    """Desde quando não há conversa nova, se faz mais de cinco minutos. Não prova que parou."""
    ultima = lida.ultima_conversa_em or lida.criada_em
    if lida.estado != "rodando" or datetime.now(UTC) - ultima <= SEM_AVANCO:
        return None
    local = ultima.astimezone()
    hoje = local.date() == datetime.now().astimezone().date()
    return f"{local:%H:%M}" if hoje else f"{local:%H:%M} de {local:%d/%m/%Y}"


def _data(instante: datetime) -> str:
    return f"{instante.astimezone():%d/%m/%Y às %H:%M}"
