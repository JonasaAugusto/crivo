"""As duas perguntas do juiz na mesma tela: uma leitura, duas respostas gravadas juntas.

Vale o mesmo de `rotulagem.py`: o modelo só recebe `ParCego`, e nada daqui diz de qual versão é a
conversa nem como ela foi avaliada. O par é criado por fora do painel; aqui só se responde.
"""

import hashlib
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import APIRouter
from sqlalchemy.orm import Session
from starlette.requests import Request
from starlette.responses import Response

from crivo.banco.leitura import _limpar
from crivo.banco.rotulagem import QUANTIDADE_MAXIMA, ErroRotulagem
from crivo.banco.rotulagem_par import (
    AndamentoPar,
    ParCego,
    Ritmo,
    gravar_par,
    ler_andamento,
    ler_par_cego,
    ritmo,
    travar_par,
)
from crivo.dados_pessoais import mascarar_texto
from crivo.painel.app import NaoEncontrado, pagina
from crivo.painel.rotulagem import _LIMITES, _QUEDAS, RESPOSTAS, Campos, _ir

rotas = APIRouter()

BLOCO = 10
CAMPOS = ("resposta1", "resposta2")
_ENDERECO = "/rotular-par/{primeira}/{segunda}"


@rotas.get(_ENDERECO)
def continuar(request: Request, primeira: uuid.UUID, segunda: uuid.UUID) -> Response:
    """Leva à primeira sem as duas respostas. Sem nenhuma, agradece."""
    andamento, _ = _ler(request, primeira, segunda)
    if andamento.proxima is not None:
        return _ir(f"{_rota(primeira, segunda)}/{andamento.proxima}")
    return _parada(request, primeira, segunda, "fim", andamento)


@rotas.get(_ENDERECO + "/pausa")
def pausa(request: Request, primeira: uuid.UUID, segunda: uuid.UUID) -> Response:
    """Depois de cada bloco, ou quando a pessoa quer parar."""
    andamento, medido = _ler(request, primeira, segunda)
    if andamento.proxima is None:
        return _ir(_rota(primeira, segunda))
    return _parada(request, primeira, segunda, "pausa", andamento, medido)


@rotas.get(_ENDERECO + "/sair")
def sair(request: Request, primeira: uuid.UUID, segunda: uuid.UUID) -> Response:
    """No caminho para as execuções, que mostram resultados: avisa, sem impedir."""
    andamento, _ = _ler(request, primeira, segunda)
    if andamento.proxima is None:
        return _ir("/")
    return _parada(request, primeira, segunda, "sair", andamento)


@rotas.get(_ENDERECO + "/{ordem}")
def conversa(request: Request, primeira: uuid.UUID, segunda: uuid.UUID, ordem: int) -> Response:
    with Session(request.app.state.motor) as sessao:
        par = ler_par_cego(sessao, primeira, segunda, ordem)
        falta = _falta(ler_andamento(sessao, primeira, segunda), ritmo(sessao, primeira))
    if par is None:
        raise NaoEncontrado
    return _conversa(request, par, par.resultados, _observacao(par), falta=falta)


@rotas.post(_ENDERECO + "/{ordem}")
def responder(
    request: Request, primeira: uuid.UUID, segunda: uuid.UUID, ordem: int, campos: Campos
) -> Response:
    marcadas = (campos.get(CAMPOS[0], ""), campos.get(CAMPOS[1], ""))
    observacao = campos.get("observacao", "")
    if not 1 <= ordem <= QUANTIDADE_MAXIMA:
        raise NaoEncontrado
    try:
        with Session(request.app.state.motor) as sessao, sessao.begin():
            travar_par(sessao, primeira, segunda, ordem)
            par = ler_par_cego(sessao, primeira, segunda, ordem)
            if par is None:
                raise NaoEncontrado
            limpa = mascarar_texto(_limpar(observacao).strip())
            # Igual ao que está gravado é clique duplo ou reenvio: não há o que fazer.
            if (par.resultados, _observacao(par)) != (marcadas, limpa):
                if par.resultados != (None, None) and campos.get("visto") != _visto(par):
                    return _conversa(request, par, marcadas, observacao, status=409, conflito=True)
                erros = {
                    campo: "Falta responder a esta pergunta."
                    for campo, marcada in zip(CAMPOS, marcadas, strict=True)
                    if marcada not in RESPOSTAS
                }
                if not erros:
                    try:
                        gravar_par(sessao, primeira, segunda, ordem, marcadas, observacao)
                    except ErroRotulagem as erro:
                        erros = {"observacao": str(erro)}
                if erros:
                    return _conversa(request, par, marcadas, observacao, status=422, erros=erros)
            andamento = ler_andamento(sessao, primeira, segunda)
    except _QUEDAS:
        return _desenhar(
            request,
            status=503,
            par=None,
            rota=_rota(primeira, segunda),
            ordem=ordem,
            perguntas=[f"Sua resposta à pergunta {n} da conversa {ordem}" for n in (1, 2)],
            marcadas=marcadas,
            observacao=observacao,
            visto=campos.get("visto", ""),
        )
    # O reenvio do mesmo formulário chega à mesma página: vale o estado, e não quem gravou.
    fim_de_bloco = andamento.feitos % BLOCO == 0 and andamento.proxima == ordem + 1
    return _ir(_rota(primeira, segunda) + ("/pausa" if fim_de_bloco else ""))


def _rota(primeira: uuid.UUID, segunda: uuid.UUID) -> str:
    return _ENDERECO.format(primeira=primeira, segunda=segunda)


def _ler(request: Request, primeira: uuid.UUID, segunda: uuid.UUID) -> tuple[AndamentoPar, Ritmo]:
    with Session(request.app.state.motor) as sessao:
        andamento = ler_andamento(sessao, primeira, segunda)
        medido = ritmo(sessao, primeira)
    if andamento is None:
        raise NaoEncontrado
    return andamento, medido


def _observacao(par: ParCego) -> str:
    """A tela grava a mesma nas duas. Se a de uma pergunta mudou uma delas, nenhuma se perde."""
    return "\n".join(dict.fromkeys(texto for texto in par.observacoes if texto))


def _visto(par: ParCego) -> str:
    """As respostas que a tela mostrava. Se mudaram desde então, trocar exige confirmar."""
    if par.resultados == (None, None):
        return "sem-resposta"
    return hashlib.sha256(repr((par.resultados, par.observacoes)).encode()).hexdigest()[:16]


def _falta(andamento: AndamentoPar | None, medido: Ritmo) -> str | None:
    """O tempo que falta, só quando o ritmo foi medido."""
    if andamento is None or andamento.proxima is None or medido.mediana_s is None:
        return None
    return _duracao(medido.mediana_s * (andamento.total - andamento.feitos))


def _duracao(segundos: float) -> str:
    minutos = round(segundos / 60)
    if minutos < 1:
        return "menos de 1 minuto"
    horas, resto = divmod(minutos, 60)
    if not horas:
        return "cerca de 1 minuto" if minutos == 1 else f"cerca de {minutos} minutos"
    return f"cerca de {horas} h" + (f" {resto} min" if resto else "")


def _parada(
    request: Request,
    primeira: uuid.UUID,
    segunda: uuid.UUID,
    tipo: str,
    andamento: AndamentoPar,
    medido: Ritmo | None = None,
) -> Response:
    """As páginas entre conversas: fim de bloco, fim de tudo e saída para as execuções."""
    return pagina(
        request,
        "rotulagem/par_fim.html",
        tipo=tipo,
        rota=_rota(primeira, segunda),
        andamento=andamento,
        faltam=andamento.total - andamento.feitos,
        fim_de_bloco=andamento.feitos > 0 and andamento.feitos % BLOCO == 0,
        tempo=_falta(andamento, medido) if medido else None,
        segundos=round(medido.mediana_s) if medido and medido.mediana_s is not None else None,
        usadas=medido.usadas if medido else 0,
    )


def _conversa(
    request: Request,
    par: ParCego,
    marcadas: Sequence[str | None],
    observacao: str,
    *,
    status: int = 200,
    erros: Mapping[str, str] | None = None,
    conflito: bool = False,
    falta: str | None = None,
) -> Response:
    """`marcadas` e `observacao` são o que o formulário mostra, gravadas ou não."""
    return _desenhar(
        request,
        status=status,
        par=par,
        rota=_rota(*par.rodadas),
        ordem=par.ordem,
        perguntas=par.perguntas,
        marcadas=marcadas,
        observacao=observacao,
        visto=_visto(par),
        gravada=_observacao(par),
        erros=erros or {},
        conflito=conflito,
        falta=falta,
    )


def _desenhar(request: Request, *, status: int, **dados: Any) -> Response:
    padrao = {"gravada": "", "erros": {}, "conflito": False, "falta": None}
    return pagina(
        request,
        "rotulagem/par.html",
        status=status,
        campos=CAMPOS,
        respostas=RESPOSTAS,
        limites=_LIMITES,
        **padrao | dados,
    )
