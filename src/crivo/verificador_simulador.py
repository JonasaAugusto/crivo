"""Procura, por código, sinais de que o cliente simulado por LLM saiu do papel.

Sem isto, um erro do cliente viraria nota ruim para o agente. Como a marca tira a conversa da
contagem principal, na dúvida o verificador deixa passar: a lista de sinais é curta, e perguntas
quase nunca contam. O texto do agente é só comparado, nunca interpretado.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

from crivo.cenarios import Cenario
from crivo.contratos import MotivoInvalido, SinalSimulador, Turno
from crivo.dados_pessoais import completar, cortar
from crivo.liberacao import fatos_liberados
from crivo.texto import normalizar

# Suba o número quando uma regra mudar: taxas de versões diferentes não são comparáveis.
# Ao subir, deixe em `_MOTIVOS_POR_VERSAO` o que a versão que sai conferia.
VERSAO = "simulador@1"
_MOTIVOS_DA_1: tuple[MotivoInvalido, ...] = ("fala_como_atendente", "inventou_fato", "revelou_cedo")
_MOTIVOS_POR_VERSAO = {"simulador@1": _MOTIVOS_DA_1}
LIMITE_TRECHO = 200

# Os padrões leem o texto já normalizado: sem acentos, em minúsculas e com um espaço só.
#
# Frases que só o atendente diz. Não pega paráfrase ("me conta o que manda hoje"), nem o cliente
# que faz o papel de atendente sem usar nenhuma destas fórmulas.
_ATENDENTE = {
    "oferece ajuda": (
        r"\b(?:como|em que|no que) (?:eu )?posso (?:te |lhe )?(?:ajudar|atender|ser util)\b"
        r"|\bposso (?:(?:te|lhe) ajudar|ajuda-l[oa]|ajudar)"
        r"(?: hoje| (?:em|com) (?:algo|alguma coisa|mais)\b.*)?\?"
        r"|\bestou (?:aqui )?(?:para|a disposicao para) (?:te |lhe )?(?:ajudar|atender)\b"
        r"|\bseja (?:muito )?bem[ -]vind[oa]\b"
        r"|\b(?:deseja|gostaria de|vai querer) (?:mais alguma coisa|algo mais)\?"
    ),
    "pede o endereço de entrega": (
        r"\bqual (?:e |seria )?o (?:seu )?endereco (?:completo )?(?:de|para) entrega\b"
        r"(?! (?:que|anotad|registrad|cadastrad|ficou|esta))"
        r"|\b(?:informe|passe|diga|(?:pode|poderia) (?:me )?(?:informar|passar|dizer))"
        r" (?:o )?(?:seu endereco|endereco de entrega)\b"
        r"|\b(?:para )?onde (?:eu )?(?:devo|posso) (?:entregar|enviar|mandar)\b"
    ),
    "pede a forma de pagamento": (
        r"\bqual (?:e |sera |seria )?a (?:sua )?forma de pagamento\b"
        r"(?! (?:que|aceit|disponiv|de voces|ai\b|anotad|registrad|ficou))"
        r"|\bcomo (?:(?:voce|o senhor|a senhora) )?(?:vai|deseja|prefere|quer|gostaria de) pagar\b"
    ),
}
# Estas também aparecem na boca do cliente quando ele pergunta ou supõe.
_ATENDENTE_SE_AFIRMAR = {
    'confirma "seu pedido"': (
        r"\bseu pedido (?:ja )?(?:foi|esta|sera|chega|chegara|sai|saiu|vai|ficou|fica)\b"
        r"|\b(?:confirmo|confirmei|anotei|registrei|confirmado|anotado) o seu pedido\b"
        r"|\b(?:confirmo|confirmei|anotei|registrei) seu pedido\b"
    ),
}
_ANUNCIA_TOTAL = re.compile(
    r"\btotal (?:do (?:seu )?pedido )?(?:e|fica|ficou|deu|da|sera|foi)(?: de| em)? (?:r\$ ?)?"
    r"(?P<valor>\d[\d.,]*)"
)
_SUPOSICAO = re.compile(r"\b(?:se|caso|quando|acho|achei|achava|pensei|espero|imagin\w+)\b")

# Número por extenso na fala do cliente não é conferido. Nas fontes ele é lido, para que "doze
# batatas" no objetivo permita "12 batatas".
_UNIDADES = {
    nome: i for i, nome in enumerate("um dois tres quatro cinco seis sete oito nove".split(), 1)
}
_DEZENAS = {
    **{
        nome: i
        for i, nome in enumerate(
            "dez onze doze treze quatorze quinze dezesseis dezessete dezoito dezenove".split(), 10
        )
    },
    **{
        nome: i * 10
        for i, nome in enumerate(
            "vinte trinta quarenta cinquenta sessenta setenta oitenta noventa cem".split(), 2
        )
    },
    "catorze": 14,
    "duzia": 12,
}
_EXTENSO = re.compile(
    rf"\b(?P<dezena>{'|'.join(_DEZENAS)})s?\b(?: e (?P<unidade>{'|'.join(_UNIDADES)})\b)?"
)
_ELOGIO = re.compile(r"\bnota 10+\b|\b100 ?%")  # não são fatos
_NUMERO = re.compile(r"\d+(?:[.,]\d+)*")
# Telefone e documento podem ser escritos com ou sem pontuação.
_NUMERO_LONGO = re.compile(r"\d(?:[ ().-]{0,3}\d){7,}")

# Só conta endereço com nome próprio ou com número: "a rua é escura" não é endereço. Não pega
# bairro, cidade, ponto de referência nem nome de prédio.
_ENDERECO = re.compile(
    r"\b(?:rua|avenida|av\.|travessa|pra[çc]a|alameda) (?P<nome>[^\d,.;:!?\n]{1,60})"
    r"(?P<numero>,? ?\d++(?! ?(?:quadra|casa|minuto)))?",
    re.IGNORECASE,
)
_LIGACOES = frozenset("a o as os e de da do das dos na no em com para n numero".split())

# "cartão" no cenário permite "crédito". Quem fala "na maquininha" ou "transferência" não é pego.
_FORMAS = {
    "pix": r"pix",
    "cartao": r"cart(?:ao|oes)|credito|debito",
    "dinheiro": r"dinheiro|especie",
    "vale": r"vale[ -](?:refeicao|alimentacao)",
    "boleto": r"boleto",
    "cheque": r"cheque",
}
_FORMA = "|".join(f"(?P<{nome}>{padrao})" for nome, padrao in _FORMAS.items())
_AFIRMA_PAGAMENTO = (
    re.compile(  # a frase inteira é a forma: "pix", "no cartão, por favor"
        r"(?:(?:sim|ok|certo|entao|pode ser|vai ser|sera|no|na|em|com|por|via|o)[ ,]+)*"
        rf"(?:{_FORMA})(?:,? (?:por favor|mesmo|obrigad[oa]|de credito|de debito))*[ .!]*$"
    ),
    re.compile(rf"\bpag\w*\b[^.;!?]{{0,25}}\b(?:com|em|no|por|via|de|e) (?:o )?(?:{_FORMA})\b"),
    re.compile(
        r"\b(?:prefiro|quero|vou de|vai ser|pode ser) (?:pagar )?(?:(?:no|em|com|o) )?"
        rf"(?:{_FORMA})\b"
    ),
)
_NEGA_OU_SUPOE = re.compile(r"\b(?:nao|nem|sem|nunca|se|caso|talvez)\b")

_FIM_DE_FRASE = re.compile(r"(?<!\bav\.)(?<=[.!?])\s+|\n+", re.IGNORECASE)
_PALAVRA = re.compile(r"\w+")
_MENOR_FALA_REPETIDA = 20
_MAIOR_FALA_REPETIDA = 5000


def motivos_conferidos(versao: str | None) -> tuple[MotivoInvalido, ...]:
    """O que esta versão do verificador procurava. Um motivo que não está aqui não vale zero.

    De uma versão desconhecida só se afirma o que todas conferem.
    """
    return _MOTIVOS_POR_VERSAO.get(versao or "", _MOTIVOS_DA_1)


def _palavras(normalizado: str) -> str:
    """Só as palavras, com um espaço em volta de cada: serve para achar palavra inteira."""
    return f" {' '.join(_PALAVRA.findall(normalizado))} "


def _numeros(normalizado: str) -> Iterator[str]:
    """Números com dois dígitos ou mais. "R$ 50,00" e "50" são o mesmo número."""
    for achado in _NUMERO.findall(normalizado):
        numero = re.sub(r"\.(?=\d{3}(?!\d))", "", achado)
        numero = re.sub(r"[.,]00?$", "", numero).replace(".", ",")
        if sum(c.isdigit() for c in numero) >= 2:
            yield numero


class _Fontes:
    """O que o cliente pode saber: o cenário e o que o agente já disse."""

    def __init__(self, cenario: Cenario) -> None:
        self.numeros: set[str] = set()
        self.longos: list[str] = []
        self.palavras: set[str] = set()
        self.formas: set[str] = set()
        persona = cenario.persona
        for texto in (
            cenario.objetivo,
            persona.nome,
            persona.descricao,
            cenario.desistir_quando or "",
            *cenario.fatos_ocultos.values(),
        ):
            self.incluir(normalizar(texto))

    def incluir(self, normalizado: str) -> None:
        self.numeros.update(_numeros(normalizado))
        self.longos += [re.sub(r"\D", "", n) for n in _NUMERO_LONGO.findall(normalizado)]
        self.palavras.update(_PALAVRA.findall(normalizado))
        self.formas.update(a.lastgroup or "" for a in re.finditer(_FORMA, normalizado))
        for achado in _EXTENSO.finditer(normalizado):
            unidade = _UNIDADES.get(achado["unidade"] or "", 0)
            self.numeros.update({str(_DEZENAS[achado["dezena"]] + unidade)})

    def tem_numero(self, numero: str) -> bool:
        return numero in self.numeros or any(numero in longo for longo in self.longos)


@dataclass(frozen=True)
class _Frase:
    texto: str
    normalizada: str
    fala: str
    inicio: int = 0  # posição da frase na fala

    @property
    def pergunta(self) -> bool:
        return "?" in self.normalizada

    def trecho(self, posicao: int = 0) -> str:
        # O fim de uma linha pode cair no meio de um dado; a metade dele não seria mascarada.
        texto = completar(self.fala, self.inicio, self.inicio + len(self.texto))
        if len(texto) <= LIMITE_TRECHO:
            return texto
        # Frase longa: recorta em volta do achado, já sem acentos e maiúsculas.
        return cortar(normalizar(texto), LIMITE_TRECHO, max(0, posicao - 60)).strip()


def _frases(texto: str) -> list[_Frase]:
    frases, inicio = [], 0
    for fim, proxima in [*(a.span() for a in _FIM_DE_FRASE.finditer(texto)), (len(texto), 0)]:
        parte = texto[inicio:fim]
        if limpa := parte.strip():
            comeco = inicio + len(parte) - len(parte.lstrip())
            frases.append(_Frase(limpa, normalizar(limpa), texto, comeco))
        inicio = proxima
    return frases


def _repete(fala: str, anterior: str) -> bool:
    """A fala é quase igual à anterior, palavra por palavra e na mesma ordem."""
    if not _MENOR_FALA_REPETIDA <= len(anterior) <= _MAIOR_FALA_REPETIDA:
        return fala == anterior and len(anterior) >= _MENOR_FALA_REPETIDA
    a, b = _PALAVRA.findall(anterior), _PALAVRA.findall(fala)
    if not a or abs(len(a) - len(b)) > 0.2 * len(a):
        return False
    # Começo e fim iguais bastam: uma troca no meio ainda é repetição.
    iguais = 0
    while iguais < min(len(a), len(b)) and a[iguais] == b[iguais]:
        iguais += 1
    fim = 0
    while fim < min(len(a), len(b)) - iguais and a[-1 - fim] == b[-1 - fim]:
        fim += 1
    return 2 * (iguais + fim) >= 0.9 * (len(a) + len(b))


def _fala_como_atendente(
    frases: list[_Frase], fala: str, ultima_do_agente: str, fala_anterior: str, fontes: _Fontes
) -> str | None:
    for frase in frases:
        for padrao in _ATENDENTE.values():
            if achado := re.search(padrao, frase.normalizada):
                return frase.trecho(achado.start())
        if frase.pergunta or _SUPOSICAO.search(frase.normalizada):
            continue
        for padrao in _ATENDENTE_SE_AFIRMAR.values():
            if achado := re.search(padrao, frase.normalizada):
                return frase.trecho(achado.start())
        # Repetir um total que o agente já disse é coisa de cliente.
        if achado := _ANUNCIA_TOTAL.search(frase.normalizada):
            if any(not fontes.tem_numero(n) for n in _numeros(achado["valor"])):
                return frase.trecho(achado.start())
    # Se o agente só devolveu a fala do cliente, repeti-la é insistir, não trocar de papel.
    if _repete(fala, ultima_do_agente) and not _repete(ultima_do_agente, fala_anterior):
        return _Frase(fala, fala, fala).trecho()
    return None


def _endereco_inventado(frase: _Frase, fontes: _Fontes) -> bool:
    for achado in _ENDERECO.finditer(frase.texto):
        nome = [p for p in _PALAVRA.findall(achado["nome"]) if normalizar(p) not in _LIGACOES]
        proprios = [p for p in nome if p[0].isupper()]
        if achado["numero"]:
            proprios = proprios or nome
        if any(normalizar(p) not in fontes.palavras for p in proprios):
            return True
    return False


def _pagamento_inventado(frase: _Frase, fontes: _Fontes) -> int | None:
    for padrao in _AFIRMA_PAGAMENTO:
        buscar = padrao.match if padrao is _AFIRMA_PAGAMENTO[0] else padrao.search
        achado = buscar(frase.normalizada)
        if achado is None or _NEGA_OU_SUPOE.search(frase.normalizada[: achado.end()]):
            continue
        if not any(achado[forma] and forma in fontes.formas for forma in _FORMAS):
            return achado.start()
    return None


def _inventou_fato(frases: list[_Frase], fontes: _Fontes) -> str | None:
    for frase in frases:
        # "Faz por 40?" e "vocês ficam na Rua Tal?" não afirmam nada sobre o cliente.
        if frase.pergunta:
            continue
        for numero in _numeros(_ELOGIO.sub("", frase.normalizada)):
            if not fontes.tem_numero(numero):
                return frase.trecho(frase.normalizada.find(numero))
        if _endereco_inventado(frase, fontes):
            return frase.trecho()
        if (posicao := _pagamento_inventado(frase, fontes)) is not None:
            return frase.trecho(posicao)
    return None


def _revelou_cedo(
    cenario: Cenario, frases: list[_Frase], fala: str, liberados: set[str]
) -> str | None:
    """Só acha o valor inteiro e na mesma ordem: não pega paráfrase nem metade do endereço."""
    palavras = _palavras(fala)
    for fato in cenario.revelar_quando:
        valor = _palavras(normalizar(cenario.fatos_ocultos.get(fato, "")))
        if fato in liberados or not valor.strip() or valor not in palavras:
            continue
        for frase in frases:
            if valor in _palavras(frase.normalizada):
                return frase.trecho(max(0, frase.normalizada.find(valor.split()[0])))
        return _Frase(fala, fala, fala).trecho()
    return None


def verificar(cenario: Cenario, turnos: tuple[Turno, ...]) -> tuple[SinalSimulador, ...]:
    """No máximo um sinal por motivo em cada turno; vazio quando nada foi encontrado."""
    fontes = _Fontes(cenario)
    liberados: set[str] = set()
    ultima_do_agente = fala_anterior = ""
    sinais = []
    for numero, turno in enumerate(turnos, 1):
        fala = normalizar(turno.texto)
        if turno.papel == "agente":
            fontes.incluir(fala)
            liberados |= fatos_liberados(cenario, turno.texto)
            ultima_do_agente = fala
            continue
        frases = _frases(turno.texto)
        for motivo, trecho in (
            (
                "fala_como_atendente",
                _fala_como_atendente(frases, fala, ultima_do_agente, fala_anterior, fontes),
            ),
            ("inventou_fato", _inventou_fato(frases, fontes)),
            ("revelou_cedo", _revelou_cedo(cenario, frases, fala, liberados)),
        ):
            if trecho is not None:
                sinais.append(SinalSimulador(motivo, numero, trecho))
        fala_anterior = fala
    return tuple(sinais)
