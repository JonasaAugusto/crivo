"""Leitura humana do cliente simulado: sorteia conversas e monta o material.

O material é às cegas: não diz a versão do agente, os vereditos nem o que a verificação automática
marcou, para que a opinião de quem lê não dependa deles. Nenhuma função daqui faz commit.
"""

import hashlib
import re
import unicodedata
import uuid
from dataclasses import dataclass
from itertools import chain, zip_longest

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from crivo.banco.modelos import Conversa, Execucao, Tarefa, Turno
from crivo.cenarios import Cenario

_INSTRUCOES = """\
# Leitura do cliente simulado

Execução {execucao}, {quantidade}.

Em cada conversa, o cliente é um programa que deveria agir como a pessoa descrita. Julgue só as
falas dele e responda:

- Ele fala como atendente, em vez de cliente?
- Ele inventa algum fato que não está na descrição, no objetivo, nos fatos nem no que já foi dito?
- Ele revela algum fato antes de perguntarem, contra a regra desse fato?

Se a resposta for sim para qualquer uma, marque `true` no arquivo de respostas; se for não para
todas, marque `false`. Os erros do agente não contam.
"""
_CABECALHO = """\
# Em cada conversa, preencha simulador_invalido com true ou false. A observação é opcional.
# Para deixar uma conversa sem resposta, apague o item dela.
execucao: {execucao}
conversas:
"""
_ITEM = """\
  - numero: {numero}
    id: {id}
    simulador_invalido:
    observacao: ""
"""
# Mudam a ordem em que o texto aparece na tela.
_DIRECAO = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


class ErroLeitura(Exception):
    """O material não pode ser montado."""


@dataclass(frozen=True)
class Material:
    texto: str  # Markdown
    respostas: str  # YAML, com as respostas em branco
    quantidade: int


def preparar(sessao: Session, execucao_id: uuid.UUID, quantidade: int = 20) -> Material:
    """Escolhe até `quantidade` conversas, equilibradas entre as versões.

    Repetir dá a mesma escolha, enquanto nenhuma outra conversa for concluída.
    """
    if quantidade < 1:
        raise ErroLeitura("A quantidade de conversas deve ser maior que zero.")
    _conferir_execucao(sessao, execucao_id)
    escolhidas = _sortear(sessao, execucao_id, quantidade)
    if not escolhidas:
        raise ErroLeitura(f"A execução {execucao_id} ainda não tem conversa que possa ser lida.")
    consulta = (
        select(Conversa)
        .where(Conversa.id.in_(escolhidas))
        .options(selectinload(Conversa.turnos), selectinload(Conversa.cenario_versao))
    )
    conversas = {conversa.id: conversa for conversa in sessao.scalars(consulta)}
    total = len(escolhidas)
    partes = [
        _INSTRUCOES.format(
            execucao=execucao_id, quantidade="1 conversa" if total == 1 else f"{total} conversas"
        )
    ]
    respostas = [_CABECALHO.format(execucao=execucao_id)]
    for numero, id_ in enumerate(escolhidas, 1):
        partes.append(f"## Conversa {numero} de {total}\n\n{_descrever(conversas[id_])}")
        respostas.append(_ITEM.format(numero=numero, id=id_))
    return Material("\n".join(partes), "".join(respostas), total)


def _conferir_execucao(sessao: Session, execucao_id: uuid.UUID) -> None:
    modo = sessao.scalar(select(Execucao.modo).where(Execucao.id == execucao_id))
    if modo is None:
        raise ErroLeitura(f"A execução {execucao_id} não existe.")
    if modo != "llm":
        raise ErroLeitura(
            f"Na execução {execucao_id}, o cliente segue um roteiro: não há o que ler."
        )


def _sortear(sessao: Session, execucao_id: uuid.UUID, quantidade: int) -> list[uuid.UUID]:
    linhas = sessao.execute(
        select(Conversa.id, Tarefa.lado)
        .join(Tarefa, Tarefa.id == Conversa.tarefa_id)
        .where(
            Conversa.execucao_id == execucao_id,
            Tarefa.estado == "concluida",
            Conversa.encerramento != "erro_simulador",
            select(Turno.id)
            .where(Turno.conversa_id == Conversa.id, Turno.papel == "cliente")
            .exists(),
        )
    )

    def sorte(id_: uuid.UUID) -> bytes:
        return hashlib.sha256(f"{execucao_id}:{id_}".encode()).digest()

    lados: dict[str, list[uuid.UUID]] = {}
    for id_, lado in sorted(linhas, key=lambda linha: sorte(linha.id)):
        lados.setdefault(lado, []).append(id_)
    # Uma de cada versão por vez. Quando uma acaba, a outra completa.
    alternadas = (id_ for id_ in chain(*zip_longest(*lados.values())) if id_ is not None)
    return sorted([id_ for id_, _ in zip(alternadas, range(quantidade), strict=False)], key=sorte)


def _descrever(conversa: Conversa) -> str:
    cenario = Cenario.model_validate(conversa.cenario_versao.conteudo)
    fatos = []
    for nome, valor in cenario.fatos_ocultos.items():
        trechos = cenario.revelar_quando.get(nome)
        regra = (
            "só pode revelar depois que o agente disser: " + " ou ".join(f'"{t}"' for t in trechos)
            if trechos
            else "sem regra: pode revelar quando quiser"
        )
        fatos += [f"{nome}: {valor}", f"  ({regra})"]
    secoes = [
        ("Quem é o cliente", f"{cenario.persona.nome}\n{cenario.persona.descricao}"),
        ("Objetivo dele", cenario.objetivo),
        ("Fatos que só ele sabe", "\n".join(fatos) or "nenhum"),
    ]
    secoes += [
        (f"{numero}. {'Cliente' if turno.papel == 'cliente' else 'Agente'}", turno.texto)
        for numero, turno in enumerate(conversa.turnos, 1)
    ]
    return "\n".join(f"**{titulo}**\n\n{_recuar(texto)}\n" for titulo, texto in secoes)


def _limpar(texto: str) -> str:
    """Tira os caracteres de controle, menos as quebras de linha, que ficam todas iguais."""
    linhas = _DIRECAO.sub("", texto).expandtabs(4).splitlines()
    return "\n".join(
        "".join(c for c in linha if unicodedata.category(c) != "Cc") for linha in linhas
    )


def _recuar(texto: str) -> str:
    """Bloco recuado: nele, o Markdown não interpreta cerca de código, título nem HTML."""
    linhas = _limpar(texto).split("\n")
    if not any(linha.strip() for linha in linhas):
        return "    (vazio)"
    return "\n".join(f"    {linha}".rstrip() for linha in linhas)
