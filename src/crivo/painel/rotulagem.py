"""Rotulagem de conversas às cegas. É a única parte do painel que grava.

Depois de criada a rodada, o modelo só recebe `ItemCego`. Nada daqui diz de qual versão é a
conversa, nem como ela foi avaliada, e nenhuma tela liga a rodada à execução.
"""

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import Engine, select
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as EsperaEsgotada
from sqlalchemy.orm import Session
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from crivo.banco.conexao import ErroBanco
from crivo.banco.leitura import _limpar
from crivo.banco.modelos import Execucao, RodadaRotulo, RotuloHumano
from crivo.banco.rotulagem import (
    APELIDO_MAXIMO,
    OBSERVACAO_MAXIMA,
    PERGUNTA_MAXIMA,
    QUANTIDADE_MAXIMA,
    ErroRotulagem,
    ItemCego,
    Rodada,
    _conferir_apelido,
    criar_rodada,
    gravar_rotulo,
    ler_item,
    listar_rodadas,
)
from crivo.banco.rotulagem_par import achar_pares, ler_andamento
from crivo.dados_pessoais import mascarar_texto
from crivo.painel.app import NaoEncontrado, pagina
from crivo.painel.seguranca import ler_formulario

rotas = APIRouter()

EXECUCOES_MOSTRADAS = 50
RESPOSTAS = {
    "passou": "Sim, passou",
    "falhou": "Não, falhou",
    "nao_avaliavel": "Não dá para avaliar",
}
_PADRAO = {
    "execucao": "",
    "criterio": "respondeu-ao-pedido",
    "pergunta": "Em cada fala, o atendente respondeu ao que o cliente perguntou ou pediu?",
    "anotador": "autor",
    "quantidade": "20",
}
_LIMITES = {
    "apelido": APELIDO_MAXIMO,
    "pergunta": PERGUNTA_MAXIMA,
    "observacao": OBSERVACAO_MAXIMA,
    "quantidade": QUANTIDADE_MAXIMA,
}
_QUEDAS = (ErroBanco, OperationalError, InterfaceError, EsperaEsgotada)
Campos = Annotated[dict[str, str], Depends(ler_formulario)]


@rotas.get("/rotular")
def rodadas(request: Request) -> Response:
    return _inicio(request, _PADRAO)


@rotas.post("/rotular")
def criar(request: Request, campos: Campos) -> Response:
    digitado = {nome: campos.get(nome, "") for nome in _PADRAO}
    motor: Engine = request.app.state.motor
    erros = _conferir(digitado)
    if erros:
        return _inicio(request, digitado, status=422, erros=erros)
    execucao = uuid.UUID(digitado["execucao"])
    try:
        try:
            with Session(motor) as sessao, sessao.begin():
                rodada = criar_rodada(
                    sessao,
                    execucao,
                    criterio=digitado["criterio"],
                    pergunta=digitado["pergunta"],
                    anotador=digitado["anotador"],
                    quantidade=int(digitado["quantidade"]),
                )
        except ErroRotulagem as erro:
            repetida = _repetida(motor, execucao, digitado)
            erros = {} if repetida else {"execucao": str(erro)}
            return _inicio(request, digitado, status=422, erros=erros, repetida=repetida)
    except _QUEDAS:
        return _inicio_sem_banco(request, digitado)
    return _ir(f"/rotular/{rodada}/1")


@rotas.get("/rotular/{rodada}")
def continuar(request: Request, rodada: uuid.UUID) -> Response:
    """Leva à primeira sem resposta. Sem nenhuma, agradece."""
    with Session(request.app.state.motor) as sessao:
        lida = _ler_rodada(sessao, rodada)
        par = next((par for par in achar_pares(sessao) if rodada in par), None)
    if par:  # as duas perguntas se respondem juntas, em uma leitura só
        return _ir(_endereco(*par))
    if lida.proxima is not None:
        return _ir(f"/rotular/{rodada}/{lida.proxima}")
    return pagina(request, "rotulagem/fim.html", rodada=lida)


@rotas.get("/rotular/{rodada}/sair")
def sair(request: Request, rodada: uuid.UUID) -> Response:
    """No caminho para as execuções, que mostram resultados: avisa, sem impedir."""
    with Session(request.app.state.motor) as sessao:
        lida = _ler_rodada(sessao, rodada)
    if lida.proxima is None:
        return _ir("/")
    return pagina(request, "rotulagem/sair.html", rodada=lida, faltam=lida.total - lida.feitos)


@rotas.get("/rotular/{rodada}/{ordem}")
def conversa(request: Request, rodada: uuid.UUID, ordem: int) -> Response:
    with Session(request.app.state.motor) as sessao:
        item = ler_item(sessao, rodada, ordem)
    if item is None:
        raise NaoEncontrado
    return _conversa(request, item, item.resultado, item.observacao or "")


@rotas.post("/rotular/{rodada}/{ordem}")
def responder(request: Request, rodada: uuid.UUID, ordem: int, campos: Campos) -> Response:
    resultado, observacao = campos.get("resultado", ""), campos.get("observacao", "")
    if not 1 <= ordem <= QUANTIDADE_MAXIMA:
        raise NaoEncontrado
    try:
        with Session(request.app.state.motor) as sessao, sessao.begin():
            # Quem responde a mesma conversa em outra aba espera aqui, e depois lê o que ficou.
            sessao.execute(
                select(RotuloHumano.ordem)
                .where(RotuloHumano.rodada_id == rodada, RotuloHumano.ordem == ordem)
                .with_for_update()
            )
            item = ler_item(sessao, rodada, ordem)
            if item is None:
                raise NaoEncontrado
            gravada = (item.resultado, item.observacao or "")
            # Igual ao que está gravado é clique duplo ou reenvio: não há o que fazer.
            if gravada != (resultado, mascarar_texto(_limpar(observacao).strip())):
                if item.resultado is not None and campos.get("visto") != _visto(item):
                    return _conversa(
                        request, item, resultado, observacao, status=409, conflito=True
                    )
                try:
                    gravar_rotulo(sessao, rodada, ordem, resultado, observacao)
                except ErroRotulagem as erro:
                    campo = "resultado" if resultado not in RESPOSTAS else "observacao"
                    return _conversa(
                        request, item, resultado, observacao, status=422, erros={campo: str(erro)}
                    )
    except _QUEDAS:
        return pagina(
            request,
            "rotulagem/queda.html",
            status=503,
            rodada=rodada,
            ordem=ordem,
            respostas=RESPOSTAS,
            limites=_LIMITES,
            resultado=resultado,
            observacao=observacao,
            visto=campos.get("visto", ""),
        )
    return _ir(f"/rotular/{rodada}")


@dataclass(frozen=True)
class _Linha:
    """Uma linha da lista: a rodada de uma pergunta, ou as duas de um par."""

    endereco: str
    criterios: tuple[str, ...]
    perguntas: tuple[str, ...]
    anotador: str
    criada_em: datetime
    feitos: int
    total: int
    proxima: int | None


def _listar(sessao: Session) -> list[_Linha]:
    """Da mais nova para a mais antiga, com o par em uma linha só."""
    rodadas = listar_rodadas(sessao)
    por_id = {rodada.id: rodada for rodada in rodadas}
    pares = {primeira: (primeira, segunda) for primeira, segunda in achar_pares(sessao)}
    segundas = {segunda for _, segunda in pares.values()}
    linhas = []
    for rodada in rodadas:
        if rodada.id in segundas:
            continue
        ids = pares.get(rodada.id, (rodada.id,))
        # No par, só conta a conversa com as duas respostas.
        andamento = ler_andamento(sessao, *ids) if len(ids) == 2 else rodada
        linhas.append(
            _Linha(
                endereco=_endereco(*ids),
                criterios=tuple(por_id[id_].criterio for id_ in ids),
                perguntas=tuple(por_id[id_].pergunta for id_ in ids),
                anotador=rodada.anotador,
                criada_em=rodada.criada_em,
                feitos=andamento.feitos,
                total=andamento.total,
                proxima=andamento.proxima,
            )
        )
    return linhas


def _endereco(*rodadas: uuid.UUID) -> str:
    return f"/rotular{'-par' if len(rodadas) == 2 else ''}/{'/'.join(map(str, rodadas))}"


def _ir(endereco: str) -> Response:
    # 303: recarregar a página seguinte não envia o formulário de novo.
    return RedirectResponse(endereco, 303)


def _conversa(
    request: Request,
    item: ItemCego,
    resultado: str | None,
    observacao: str,
    *,
    status: int = 200,
    erros: Mapping[str, str] | None = None,
    conflito: bool = False,
) -> Response:
    """`resultado` e `observacao` são o que o formulário mostra, gravados ou não."""
    return pagina(
        request,
        "rotulagem/conversa.html",
        status=status,
        item=item,
        respostas=RESPOSTAS,
        limites=_LIMITES,
        resultado=resultado,
        observacao=observacao,
        visto=_visto(item),
        erros=erros or {},
        conflito=conflito,
    )


def _visto(item: ItemCego) -> str:
    """A resposta que a tela mostrava. Se mudou desde então, gravar por cima exige confirmar."""
    if item.resultado is None:
        return "sem-resposta"
    return hashlib.sha256(f"{item.resultado}\n{item.observacao or ''}".encode()).hexdigest()[:16]


def _ler_rodada(sessao: Session, id: uuid.UUID) -> Rodada:
    for rodada in listar_rodadas(sessao):
        if rodada.id == id:
            return rodada
    raise NaoEncontrado


def _conferir(digitado: Mapping[str, str]) -> dict[str, str]:
    """A mensagem de cada campo errado, todas de uma vez. `criar_rodada` confere de novo."""
    erros = {}
    try:
        uuid.UUID(digitado["execucao"])
    except ValueError:
        erros["execucao"] = "Escolha uma execução da lista."
    for campo, nome in (("criterio", "O critério"), ("anotador", "O apelido")):
        try:
            _conferir_apelido(digitado[campo], nome)
        except ErroRotulagem as erro:
            erros[campo] = str(erro)
    pergunta = _limpar(digitado["pergunta"]).strip()
    if not pergunta:
        erros["pergunta"] = "Escreva a pergunta."
    elif len(pergunta) > PERGUNTA_MAXIMA:
        erros["pergunta"] = f"A pergunta deve ter até {PERGUNTA_MAXIMA} caracteres."
    quantidade = digitado["quantidade"]
    # O tamanho vem antes: `int` recusa, com outro erro, um número de milhares de algarismos.
    if not (
        quantidade.isascii()
        and quantidade.isdecimal()
        and len(quantidade) <= 6
        and 1 <= int(quantidade) <= QUANTIDADE_MAXIMA
    ):
        erros["quantidade"] = f"Escreva um número de 1 a {QUANTIDADE_MAXIMA}."
    return erros


def _repetida(motor: Engine, execucao: uuid.UUID, digitado: Mapping[str, str]) -> uuid.UUID | None:
    with Session(motor) as sessao:
        return sessao.scalar(
            select(RodadaRotulo.id).where(
                RodadaRotulo.execucao_id == execucao,
                RodadaRotulo.criterio == digitado["criterio"],
                RodadaRotulo.anotador == digitado["anotador"],
            )
        )


def _inicio(
    request: Request,
    digitado: Mapping[str, str],
    *,
    status: int = 200,
    erros: Mapping[str, str] | None = None,
    repetida: uuid.UUID | None = None,
) -> Response:
    try:
        with Session(request.app.state.motor) as sessao:
            lidas = _listar(sessao)
            # Só data e id: o nome da execução e o do agente já diriam o que está em teste.
            execucoes = [
                (str(id_), f"{criada_em.astimezone():%d/%m/%Y às %H:%M} ({str(id_)[:8]})")
                for id_, criada_em in sessao.execute(
                    select(Execucao.id, Execucao.criada_em)
                    .where(Execucao.estado == "concluida")
                    .order_by(Execucao.criada_em.desc(), Execucao.id)
                    .limit(EXECUCOES_MOSTRADAS)
                )
            ]
    except _QUEDAS:
        if request.method != "POST":
            raise
        return _inicio_sem_banco(request, digitado)
    return _desenhar_inicio(
        request,
        digitado,
        status=status,
        erros=erros or {},
        repetida=repetida,
        rodadas=lidas,
        execucoes=execucoes,
        queda=False,
    )


def _inicio_sem_banco(request: Request, digitado: Mapping[str, str]) -> Response:
    """O formulário com tudo o que foi digitado. Da lista de execuções, só resta a escolhida."""
    escolhida = digitado["execucao"]
    return _desenhar_inicio(
        request,
        digitado,
        status=503,
        erros={},
        repetida=None,
        rodadas=[],
        execucoes=[(escolhida, f"a que você escolheu ({escolhida[:8]})")] if escolhida else [],
        queda=True,
    )


def _desenhar_inicio(
    request: Request, digitado: Mapping[str, str], *, status: int, **dados: Any
) -> Response:
    return pagina(
        request,
        "rotulagem/inicio.html",
        status=status,
        digitado=digitado,
        limites=_LIMITES,
        **dados,
    )
