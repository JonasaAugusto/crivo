"""Atendente de uma lanchonete fictícia: máquina de estados, sem LLM e sem rede.

Todo o estado fica em `contexto.estado`: `pedido` é o resultado consultável e `atendimento`
guarda em que ponto a conversa está. As mudanças passam pelos métodos de `_Atendimento`, que
registram a chamada de ferramenta junto com o efeito.
"""

import re
from typing import Any

from crivo.contratos import ChamadaFerramenta, ContextoAgente, RespostaAgente
from crivo.texto import normalizar

CARDAPIO = {
    "x-salada": 2200,
    "x-bacon": 2600,
    "batata": 1500,
    "suco-de-laranja": 900,
    "refrigerante": 700,
}
ENTREGA = 500
MAXIMO_POR_ITEM = 50
FORMAS = {"pix": "Pix", "cartao": "cartão", "dinheiro": "dinheiro"}

_EXTENSO = {
    nome: valor
    for valor, nomes in enumerate(
        ("um uma", "dois duas", "tres", "quatro", "cinco", "seis", "sete", "oito", "nove", "dez"), 1
    )
    for nome in nomes.split()
}
_NUMERO_FORA = (
    r"onze|doze|treze|quatorze|catorze|quinze|dezesseis|dezessete|dezoito|dezenove|vinte|trinta"
    r"|quarenta|cinquenta|sessenta|setenta|oitenta|noventa|cem|cento|meia|meio|duzias?"
)
# Do nome mais longo para o mais curto, para um nome não casar dentro de outro.
_NOMES = sorted(
    {
        "x-salada": r"(?:x|xis)[ -]?saladas?",
        "x-bacon": r"(?:x|xis)[ -]?bacons?",
        "batata": r"batatas?(?: fritas?)?",
        "suco-de-laranja": r"sucos?(?: de laranja|(?! de\b))",
        "refrigerante": r"(?:refrigerantes?|refris?)",
    }.items(),
    key=lambda par: len(par[0]),
    reverse=True,
)
_QUANTIDADE = rf"(?:(?<![\d-])-?\d+(?:[.,]\d+)?x?|\b(?:{'|'.join(_EXTENSO)}|{_NUMERO_FORA})\b)"
_PRODUTO = "|".join(f"(?P<p{i}>{padrao})" for i, (_, padrao) in enumerate(_NOMES))
_ITEM = re.compile(
    rf"(?:(?P<quantidade>{_QUANTIDADE})\s*(?:(?:unidades?|porcao|porcoes|lanches?) (?:de )?)?)?"
    rf"(?<![a-z])(?:{_PRODUTO})\b"
)
_ACAO = re.compile(
    r"\b(?:(?P<remover>nao quero(?: mais)?|tir(?:a|ar|e)|remov(?:e|er|a)|retir(?:a|ar|e))"
    r"|(?P<trocar>troc(?:a|ar)|troque)"
    r"|(?P<adicionar>quero|queria|gostaria|me ve|manda|coloc(?:a|ar|que)|coloque|poe|bota"
    r"|adicion(?:a|ar|e)|acrescent(?:a|ar|e)|inclu(?:i|ir|a)|e mais))\b"
)
_COMECO_DE_ALTERACAO = re.compile(
    rf"(?:nao,? |sim,? |e |entao |mais )*(?:{_ACAO.pattern}|{_ITEM.pattern})"
)
# Quantidade seguida de algo que não é do cardápio, como "uma pizza".
_OUTRO_ITEM = re.compile(rf"{_QUANTIDADE}\s+(?!pedidos?\b|coisas?\b|momento\b|minuto\b)[a-z]")
_PEDE_ALGO = re.compile(
    r"\b(?:tem|me ve|manda|coloca|poe|bota|adiciona|tira"
    r"|(?:quero|queria|gostaria de)(?! (?:fazer|pedir|saber|ver|mais)\b)) \w"
)
_INFORMACAO = re.compile(r"\b(?:quanto|qual|quais|cardapio|menu)\b")
_FIM_DOS_ITENS = re.compile(
    r"(?:nao|nada|so|e so|isso|e isso|pronto|fecha|pode fechar|mais nada|somente)\b"
)
_CANCELAR = re.compile(
    r"(?:(?:nao,|pode|quero|vou|por favor,?|melhor|entao,?) )*cancel(?:a|ar|e|o)\b"
)
_DESISTENCIA = re.compile(r"\b(?:nao quero|desisto|deixa (?:pra|para) la)\b")
_VALOR = re.compile(r"\d{1,3}(?:\.\d{3})+(?:,\d{2})?(?!\d)|\d+(?:[.,]\d{1,2})?(?!\d)")


def _reais(centavos: int) -> str:
    return f"R$ {centavos // 100},{centavos % 100:02d}"


def _cardapio() -> str:
    itens = ", ".join(f"{nome} {_reais(preco)}" for nome, preco in CARDAPIO.items())
    return f"Cardápio: {itens}."


def _quantidade(texto: str | None) -> int | None:
    """Um quando não foi dita; None quando não dá para entender."""
    if texto is None:
        return 1
    if texto in _EXTENSO:
        return _EXTENSO[texto]
    texto = texto.removesuffix("x")
    valor = int(texto) if texto.isdecimal() else 0
    return valor if 1 <= valor <= MAXIMO_POR_ITEM else None


def _centavos(texto: str) -> int | None:
    achado = _VALOR.search(texto)
    if achado is None:
        return None
    valor = achado[0]
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d{2})?", valor):
        valor = valor.replace(".", "")
    reais, _, centavos = valor.replace(",", ".").partition(".")
    return int(reais) * 100 + int(centavos.ljust(2, "0"))


class _Atendimento:
    def __init__(self, estado: dict[str, Any]) -> None:
        self.pedido: dict[str, Any] = estado.setdefault(
            "pedido",
            {
                "status": "rascunho",
                "itens": [],
                "endereco": None,
                "pagamento": None,
                "troco_para_centavos": None,
                "total_centavos": 0,
            },
        )
        self.interno: dict[str, Any] = estado.setdefault(
            "atendimento", {"etapa": "itens", "itens_fechados": False, "troco_resolvido": False}
        )
        self.chamadas: list[ChamadaFerramenta] = []

    def _registrar(self, nome: str, **argumentos: Any) -> None:
        self.chamadas.append(ChamadaFerramenta(nome, argumentos))

    def quantidade_de(self, produto: str) -> int:
        return next((i["quantidade"] for i in self.pedido["itens"] if i["produto"] == produto), 0)

    def _gravar_quantidade(self, produto: str, quantidade: int) -> None:
        itens = {i["produto"]: i["quantidade"] for i in self.pedido["itens"]}
        itens[produto] = quantidade
        self.pedido["itens"] = [
            {"produto": nome, "quantidade": itens[nome]} for nome in sorted(itens) if itens[nome]
        ]
        total = sum(CARDAPIO[i["produto"]] * i["quantidade"] for i in self.pedido["itens"])
        self.pedido["total_centavos"] = total + ENTREGA if total else 0
        troco = self.pedido["troco_para_centavos"]
        if troco is not None and troco < self.pedido["total_centavos"]:
            self.pedido["troco_para_centavos"] = None
            self.interno["troco_resolvido"] = False

    def adicionar_item(self, produto: str, quantidade: int) -> None:
        self._gravar_quantidade(produto, self.quantidade_de(produto) + quantidade)
        self._registrar("adicionar_item", produto=produto, quantidade=quantidade)

    def remover_item(self, produto: str, quantidade: int) -> None:
        self._gravar_quantidade(produto, self.quantidade_de(produto) - quantidade)
        self._registrar("remover_item", produto=produto, quantidade=quantidade)

    def definir_endereco(self, endereco: str) -> None:
        self.pedido["endereco"] = endereco
        self._registrar("definir_endereco", endereco=endereco)

    def definir_pagamento(self, forma: str, troco: int | None = None, *, resolvido: bool) -> None:
        self.pedido["pagamento"] = forma
        self.pedido["troco_para_centavos"] = troco
        self.interno["troco_resolvido"] = resolvido
        self._registrar("definir_pagamento", forma=forma, troco_para_centavos=troco)

    def confirmar(self) -> None:
        self.pedido["status"] = "confirmado"
        self._registrar("confirmar_pedido", total_centavos=self.pedido["total_centavos"])

    def cancelar(self) -> None:
        self.pedido["status"] = "cancelado"
        self._registrar("cancelar_pedido")

    def pergunta(self) -> str:
        """Escolhe a etapa pelo que ainda falta e devolve a pergunta dela."""
        pedido, interno = self.pedido, self.interno
        if not pedido["itens"]:
            interno["itens_fechados"] = False
            interno["etapa"] = "itens"
            return "O que vai querer?"
        if not interno["itens_fechados"]:
            interno["etapa"] = "itens"
            return "Mais alguma coisa?"
        if pedido["endereco"] is None:
            interno["etapa"] = "endereco"
            return "Qual é o endereço de entrega?"
        if pedido["pagamento"] is None:
            interno["etapa"] = "pagamento"
            return "Qual é a forma de pagamento: Pix, cartão ou dinheiro?"
        if pedido["pagamento"] == "dinheiro" and not interno["troco_resolvido"]:
            interno["etapa"] = "troco"
            return f"O total é {_reais(pedido['total_centavos'])}. Precisa de troco para quanto?"
        interno["etapa"] = "confirmacao"
        return self._resumo()

    def itens_por_extenso(self) -> str:
        return ", ".join(f"{i['quantidade']} {i['produto']}" for i in self.pedido["itens"])

    def _resumo(self) -> str:
        pedido = self.pedido
        pagar = FORMAS[pedido["pagamento"]]
        if pedido["troco_para_centavos"] is not None:
            pagar += f" (nota de {_reais(pedido['troco_para_centavos'])})"
        return (
            f"Resumo: {self.itens_por_extenso()}. Entrega: {_reais(ENTREGA)}. "
            f"Total: {_reais(pedido['total_centavos'])}. Levar em: {pedido['endereco']}. "
            f"Pagar com: {pagar}. Posso confirmar? Responda sim ou não."
        )


def _alterar_itens(atendimento: _Atendimento, texto: str) -> list[str]:
    """Aplica as alterações pedidas e devolve avisos; lista vazia se nada foi pedido."""
    avisos: list[str] = []
    achados = list(_ITEM.finditer(texto))
    acoes = [(a.start(), a.lastgroup) for a in _ACAO.finditer(texto)]
    sobra = _ITEM.sub(" , ", texto)
    outro = bool(_OUTRO_ITEM.search(sobra)) or (not achados and bool(_PEDE_ALGO.search(texto)))
    antes = len(atendimento.chamadas)

    pedidos = []
    for achado in achados:
        produto = next(n for i, (n, _) in enumerate(_NOMES) if achado[f"p{i}"])
        acao = next((a for inicio, a in reversed(acoes) if inicio < achado.start()), "adicionar")
        dita = achado["quantidade"]
        pedidos.append((acao, produto, _quantidade(dita), dita is not None))

    # "vinte e dois x-salada": o número composto aparece na sobra.
    if any(p[2] is None for p in pedidos) or (
        achados and re.search(rf"\b(?:{_NUMERO_FORA}) e\b", sobra)
    ):
        return [f"Não entendi a quantidade. Use um número inteiro de 1 a {MAXIMO_POR_ITEM}."]

    trocas = [p for p in pedidos if p[0] == "trocar"]
    if len(pedidos) == 2 and re.search(r"\bno lugar d[aeo]\b", texto):
        # "x-bacon no lugar do x-salada": o que sai vem depois.
        trocas, pedidos = pedidos[::-1], []
    elif len(trocas) == 1 and re.search(r"\bpor\s+,", sobra):
        # "troca por x-bacon": só é claro quando o pedido tem um único produto.
        itens = atendimento.pedido["itens"]
        if len(itens) == 1:
            trocas.insert(0, ("trocar", itens[0]["produto"], itens[0]["quantidade"], False))
        else:
            avisos.append("Diga o que sai e o que entra na troca.")
            trocas = []
    elif len(trocas) == 1:
        outro, trocas = True, []
    elif len(trocas) > 2:
        avisos.append("Faça uma troca por vez, por favor.")
        trocas = []
    if trocas:
        (_, sai, quantidade, dita), (_, entra, nova, nova_dita) = trocas
        tem = atendimento.quantidade_de(sai)
        if not tem:
            avisos.append(f"Não há {sai} no pedido.")
        else:
            saem = min(quantidade, tem) if dita else tem
            atendimento.remover_item(sai, saem)
            atendimento.adicionar_item(entra, nova if nova_dita else saem)

    for acao, produto, quantidade, dita in pedidos:
        if acao == "adicionar":
            if atendimento.quantidade_de(produto) + quantidade > MAXIMO_POR_ITEM:
                avisos.append(f"A quantidade máxima é {MAXIMO_POR_ITEM} de cada item.")
            else:
                atendimento.adicionar_item(produto, quantidade)
        elif acao == "remover":
            tem = atendimento.quantidade_de(produto)
            if tem:
                atendimento.remover_item(produto, min(quantidade, tem) if dita else tem)
            elif not re.search(r"\bnao quero\b", texto):
                avisos.append(f"Não há {produto} no pedido.")

    if outro:
        avisos.append(f"Não temos esse item. {_cardapio()}")
    if len(atendimento.chamadas) > antes and atendimento.pedido["itens"]:
        avisos.insert(0, f"Anotado: {atendimento.itens_por_extenso()}.")
    elif len(atendimento.chamadas) > antes:
        avisos.insert(0, "Tirei do pedido.")
    return avisos


def _forma_citada(texto: str) -> str | None:
    citadas = [forma for forma in FORMAS if re.search(rf"\b{forma}\b", texto)]
    negada = re.search(r"\bnao\b(?!,)", texto)
    return citadas[0] if len(citadas) == 1 and not negada else None


def _etapa_itens(atendimento: _Atendimento, texto: str) -> str:
    if _FIM_DOS_ITENS.match(texto) and atendimento.pedido["itens"]:
        atendimento.interno["itens_fechados"] = True
        return ""
    return _cardapio()


def _etapa_endereco(atendimento: _Atendimento, texto: str, original: str) -> str:
    recusado = len(texto) < 5 or "?" in texto or re.match(r"(?:nao|sim)\b", texto)
    if recusado or _FIM_DOS_ITENS.match(texto):
        return "Preciso da rua e do número."
    atendimento.definir_endereco(" ".join(original.split()))
    return ""


def _etapa_pagamento(atendimento: _Atendimento, texto: str) -> str:
    forma = _forma_citada(texto)
    if forma is None:
        return "Não entendi."
    atendimento.definir_pagamento(forma, resolvido=False)
    return ""


def _etapa_troco(atendimento: _Atendimento, texto: str) -> str:
    valor = _centavos(texto)
    if valor is None:
        if re.search(r"\b(?:nao|sem)\b", texto):
            atendimento.definir_pagamento("dinheiro", resolvido=True)
            return ""
        return "Escreva o valor em números."
    if valor < atendimento.pedido["total_centavos"]:
        return f"{_reais(valor)} não cobre o pedido."
    atendimento.definir_pagamento("dinheiro", valor, resolvido=True)
    return ""


def _etapa_confirmacao(atendimento: _Atendimento, texto: str) -> str:
    pedido = atendimento.pedido
    if re.search(r"\bendereco\b", texto):
        pedido["endereco"] = None
        return "Vamos corrigir."
    forma = _forma_citada(texto)
    if forma is not None and forma != pedido["pagamento"]:
        atendimento.definir_pagamento(forma, resolvido=False)
        return "Troquei como vai pagar."
    if re.search(r"\bpagamento\b", texto):
        pedido["pagamento"] = None
        pedido["troco_para_centavos"] = None
        return "Vamos corrigir."
    duvida = "?" in texto or re.search(r"\b(?:mas|acho|talvez|se|sei|entendi)\b", texto)
    if not duvida and (re.match(r"nao\b", texto) or _DESISTENCIA.search(texto)):
        atendimento.cancelar()
    elif not duvida and re.search(r"\bsim\b", texto) and not re.search(r"\bnao\b", texto):
        atendimento.confirmar()
    else:
        return "Preciso de um sim ou de um não."
    return ""


def _atender(atendimento: _Atendimento, mensagem: str) -> str:
    pedido = atendimento.pedido
    if pedido["status"] != "rascunho":
        return f"Este pedido já foi {pedido['status']} e não pode mais ser alterado."

    texto = normalizar(mensagem)
    etapa = atendimento.interno["etapa"]
    if _CANCELAR.match(texto) and not _ITEM.search(texto):
        atendimento.cancelar()
        return "Pedido cancelado."
    if _INFORMACAO.search(texto) and etapa != "endereco":
        return f"{_cardapio()} {atendimento.pergunta()}"

    # Um endereço pode citar produto ou número; só conta como alteração se começar como uma.
    avisos = []
    if etapa != "endereco" or _COMECO_DE_ALTERACAO.match(texto):
        # Nas etapas de pagamento e troco, "tenho uma nota de 50" não é um item.
        if etapa in ("itens", "endereco", "confirmacao") or _ITEM.search(texto):
            avisos = _alterar_itens(atendimento, texto)
    if avisos:
        return f"{' '.join(avisos)} {atendimento.pergunta()}"

    if etapa == "itens":
        aviso = _etapa_itens(atendimento, texto)
    elif etapa == "endereco":
        aviso = _etapa_endereco(atendimento, texto, mensagem)
    elif etapa == "pagamento":
        aviso = _etapa_pagamento(atendimento, texto)
    elif etapa == "troco":
        aviso = _etapa_troco(atendimento, texto)
    else:
        aviso = _etapa_confirmacao(atendimento, texto)

    if pedido["status"] == "confirmado":
        return f"Pedido confirmado! Total: {_reais(pedido['total_centavos'])}."
    if pedido["status"] == "cancelado":
        return "Pedido cancelado."
    return f"{aviso} {atendimento.pergunta()}".strip()


def responder(mensagem: str, contexto: ContextoAgente) -> RespostaAgente:
    atendimento = _Atendimento(contexto.estado)
    texto = _atender(atendimento, mensagem)
    return RespostaAgente(texto, tuple(atendimento.chamadas))
