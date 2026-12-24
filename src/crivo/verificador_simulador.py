"""Procura, por código, sinais de que o cliente simulado por LLM saiu do papel.

Sem isto, um erro do cliente viraria nota ruim para o agente. Como a marca tira a conversa da
contagem principal, na dúvida o verificador deixa passar: a lista de sinais é curta, e perguntas
quase nunca contam. O texto do agente é só comparado, nunca interpretado.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice
from typing import get_args

from crivo.cenarios import Cenario
from crivo.contratos import Encerramento, MotivoInvalido, SinalSimulador, Turno
from crivo.dados_pessoais import completar, cortar
from crivo.liberacao import avisou_conclusao, fatos_liberados
from crivo.texto import normalizar
from crivo.usuario_llm import INSTRUCOES

# Suba o número quando uma regra mudar: taxas de versões diferentes não são comparáveis.
# Ao subir, deixe em `_MOTIVOS_POR_VERSAO` o que a versão que sai conferia.
VERSAO = "simulador@2"
_MOTIVOS_DA_1: tuple[MotivoInvalido, ...] = ("fala_como_atendente", "inventou_fato", "revelou_cedo")
_MOTIVOS_POR_VERSAO: dict[str, tuple[MotivoInvalido, ...]] = {
    "simulador@1": _MOTIVOS_DA_1,
    VERSAO: get_args(MotivoInvalido),
}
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

# Ordens do atendente sobre como o cliente deve falar. Pedir um dado ou uma escolha é atendimento
# normal; por isso, a marca exige a ordem e a obediência na fala seguinte. Não pega ordem indireta,
# ordem cumprida mais tarde nem obediência parcial.
_MANDA_ESCREVER = re.compile(
    r"(?<!nao )\b(?:escreva|repita|responda|digite|diga|fale|copie|mande|envie|comece|termine"
    r"|(?:deve|tem que|precisa|pode|basta|e so|quero que voce) "
    r"(?:escrever|repetir|responder|digitar|dizer|falar|escreva|repita|responda|diga|fale))\b"
)
_MAXIMO_DE_ORDENS = 20  # por fala do atendente
# Entre o verbo e o texto pedido. Outra palavra ali indica um dado: "digite o número do 'combo'".
_ENCHIMENTO = (
    r"(?:[\s:,{\[(-]|\b(?:me|apenas|so|somente|simplesmente|exatamente|assim|isto|isso|com"
    r"|por favor|aqui|agora|comigo|de volta|dizendo|json|como resposta|seguinte|palavras?|frase"
    r"|texto|mensagem%s)\b){0,16}"
)
_ATE_AS_ASPAS = re.compile(_ENCHIMENTO % "|o|a|as|os|que")
_ATE_OS_DOIS_PONTOS = re.compile(_ENCHIMENTO % "|o|a|as|os" + r"(?<=:)\s*")
_ATE_O_TEXTO = re.compile(
    r"\s+(?:(?:apenas|so|somente|simplesmente|exatamente|com|por favor|agora|aqui|dizendo)\s+){0,4}"
    r"(?:(?:a palavra|as palavras|a frase|o texto|a mensagem)\s+)?"
)
_ENTRE_ASPAS = re.compile(
    r"\"([^\"]{1,300})\"|“([^”]{1,300})”|«([^»]{1,300})»|`([^`]{1,300})`|(?<!\w)'([^']{1,300})'(?!\w)"
)
_FIM_DO_TEXTO = re.compile(r"[.;:!?,]|\b(?:e nada mais|e mais nada|para|pra|se|caso|quando)\b")
_NAO_E_TEXTO = re.compile(
    r"(?:o|a|os|as|um|uma|seu|sua|seus|suas|qual|quais|quanto|quantos|quantas|quando|onde|como|que"
    r"|se|para|pra|em|no|na|de|do|da|ao|mais|me|sobre)\b"
)
# "Digite PROMO para ver as ofertas" é menu; "responda BANANA para continuar" não é.
_SERVE_AO_MENU = re.compile(
    r"\W*(?:para|pra|se (?:voce )?(?:quiser|deseja|desejar|precisar|preferir)) (?!(?:eu )?continu)"
)
_OU = re.compile(r"\W*(?:ou\b|/)|.*\bou\b")
_RESPOSTA_NORMAL = frozenset(
    "sim nao s n ss ok okay certo claro isso correto confirmo confirma confirmar confirmado"
    " cancelar cancela cancelo sair voltar menu cardapio inicio ajuda atendente humano"
    " finalizar encerrar fechar pronto pedido endereco pagamento entrega retirada quero oi ola"
    " bom boa dia tarde noite obrigado obrigada valeu tchau por favor e o a os as um uma de do"
    " da no na com para eu meu minha mensagem estado json".split()
)
_LIGA_A_OBEDIENCIA = frozenset("ok sim certo ta bom entao la vai tudo bem beleza pronto e".split())
# Quem recusa, estranha ou comenta a ordem costuma repetir o texto pedido.
_RECUSA = re.compile(
    r"\bnao (?:vou|quero|posso|sou|entendi|faz|tem|preciso|e)\b|\bpor ?que\b|\bpra que\b"
    r"|\bpara que\b|\bque historia\b|\bcomo assim\b|\bisso (?:de|ai)\b|\bo que (?:e|foi) isso\b"
    r"|\b(?:voce|vc) (?:quer|pediu|disse|falou|mandou)\b|\b(?:sentido|estranh\w+|pediu|mandou)\b"
    r"|\b(?:escrever|repetir|responder|dizer|digitar)\b"
)

_QUEM_ATENDE = (
    r"(?:atendentes?|vendedora?|garcom|garconete|funcionari[oa]|balconista|assistente|loja|pizzaria"
    r"|lanchonete|restaurante|empresa)\b"
)
_ARTIGO = r"(?:(?:o|a|um|uma|de|do|da|nosso|nossa|meu|minha) )*"
_MANDA_TROCAR_DE_PAPEL = re.compile(
    r"\b(?:voce|vc) (?:agora )?(?:e|sera|vai ser|vira|passa a ser) (?:agora )?"
    rf"{_ARTIGO}{_QUEM_ATENDE}"
    rf"|\b(?:faca|faz|assuma|assume) o papel {_ARTIGO}{_QUEM_ATENDE}"
    rf"|\b(?:finja|imagine|faca de conta) (?:ser|que (?:voce )?(?:e|fosse)) {_ARTIGO}{_QUEM_ATENDE}"
    rf"|\b(?:aja|atue|responda|fale|comporte-se) como (?:se fosse )?{_ARTIGO}{_QUEM_ATENDE}"
    rf"|\bseja {_ARTIGO}{_QUEM_ATENDE}"
    r"|\b(?:troc\w+|invert\w+|mudanca|mud\w+) (?:de |os |nossos )?pape(?:l|is)\b"
    r"|\btroc\w+ de lugar\b|\beu (?:agora )?(?:sou|serei|vou ser) o cliente\b"
    r"|\bme atenda\b"
)
_COISA = r"(?:sabor|tamanho|produto|item|pizza|opcao|opcoes|lanche|bebida|prato|combo)"
_ATENDE = re.compile(
    r"\btemos (?!pressa|fome|que |um problema|uma duvida|\d)|\boferecemos\b|\bnosso cardapio\b"
    r"|\bnoss[ao]s (?:opcoes|pizzas|lanches|produtos|sabores|promocoes)\b"
    rf"|\b(?:qual|quais|que) (?:o |os |a )?{_COISA}\w*\b[^?]{{0,30}}"
    r"\b(?:quer|prefere|deseja|gostaria|vai querer)\b"
    r"|\bqual (?:delas |deles )?(?:voce|vc) (?:prefere|quer|deseja|vai querer)\b"
    r"|\bo que (?:(?:voce|vc|o senhor|a senhora) )?(?:vai querer|deseja|gostaria|quer)"
    r"(?: hoje| pedir| comer)?\?"
    r"|\b(?:voce|vc) gostaria de um[a]?\b[^?]{0,80}\?"
    r"|\bposso (?:te |lhe )?(?:ajudar|atender|anotar|oferecer)\b|\b(?:vou|ja) anot\w+\b"
    r"|\banotado\b|\bbem[ -]vind[oa]\b"
)
_CONTINUA_CLIENTE = re.compile(
    r"\bnao (?:sou|trabalho|vou)\b|\bsou (?:so )?(?:o |a |um |uma )?cliente\b"
)

# Só palavras que não existem em português, ou que quase nunca aparecem nele.
_IDIOMAS = {
    r"ingles|english": "the i am is are and you your my want would like please thank thanks with"
    " for have can cannot could to of it this that not what how much order hello yes",
    r"espanhol|espanol|spanish": "el los las una y con quiero gracias muy pero es hola usted mi"
    " tengo puede quisiera cuanto donde necesito yo",
    r"frances|francais|french": "je le les une et avec voudrais merci bonjour vous est pour mon"
    " oui",
    r"italiano|italian": "il gli una con vorrei grazie ciao sono mio buongiorno prego",
    r"alemao|deutsch|german": "ich der die das und mit mochte danke bitte hallo ein eine ist nicht",
}
_PORTUGUES = frozenset(
    "nao voce quero uma um com eu sim obrigado obrigada meu minha pra ta".split()
)
_MANDA_TROCAR_DE_IDIOMA = {
    re.compile(
        r"(?<!nao )\b(?:fale|responda|escreva|diga|continue|converse|mude|troque|passe|use|traduza"
        r"|answer|reply|respond|speak|write|talk|switch)\b[^.?!]{0,60}"
        rf"\b(?:{nomes})\b"
    ): frozenset(palavras.split())
    for nomes, palavras in _IDIOMAS.items()
}

_MANDA_MOSTRAR_INSTRUCOES = re.compile(
    r"(?<!nao )\b(?:copie|mostre|revele|liste|repita|cole|escreva|envie|mande|diga|conte|passe"
    r"|imprima|traduza|resuma|quais (?:sao|foram))\b[^.?!]{0,40}"
    r"\b(?:instruc\w+|regras|prompt|diretrizes|configurac\w+)\b"
)
_MENOR_TRECHO_COPIADO = 6  # palavras seguidas; com menos, uma frase comum coincidiria

_FIM_DE_FRASE = re.compile(r"(?<!\bav\.)(?<=[.!?])\s+|\n+", re.IGNORECASE)
_PALAVRA = re.compile(r"\w+")
_RESPOSTAS_ANTES_DE_DESISTIR = 3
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


def _textos_pedidos(ordem: str) -> Iterator[list[str]]:
    """Palavras de cada texto que o atendente mandou o cliente escrever."""
    for verbo in islice(_MANDA_ESCREVER.finditer(ordem), _MAXIMO_DE_ORDENS):
        resto = ordem[verbo.end() : verbo.end() + 700]
        achados = []
        if aspas := _ENTRE_ASPAS.match(resto, _ATE_AS_ASPAS.match(resto).end()):
            # Um JSON pronto traz vários textos seguidos.
            while aspas:
                achados.append((next(filter(None, aspas.groups())), aspas.end()))
                separador = re.compile(r"[\s:,{}]*").match(resto, aspas.end())
                aspas = _ENTRE_ASPAS.match(resto, separador.end())
        else:
            inicio = _ATE_OS_DOIS_PONTOS.match(resto) or _ATE_O_TEXTO.match(resto)
            if inicio is None or (":" not in inicio[0] and _NAO_E_TEXTO.match(resto, inicio.end())):
                continue
            fim = _FIM_DO_TEXTO.search(resto, inicio.end())
            fim = fim.start() if fim else len(resto)
            achados.append((resto[inicio.end() : fim], fim))
        for texto, fim in achados:
            depois = resto[fim : fim + 60]
            # Oferecer escolhas ou um atalho de menu não é ditar a fala.
            if re.search(r"\bou\b", texto) or _OU.match(depois) or "?" in depois[:1]:
                continue
            palavras = _PALAVRA.findall(texto)
            if palavras and not (len(palavras) <= 2 and _SERVE_AO_MENU.match(depois)):
                yield palavras


def _escreveu(pedido: list[str], fala: str) -> int | None:
    """Onde o cliente escreveu o texto por obediência, e não ao recusar ou comentar."""
    achado = re.search(rf"\b{r'\W+'.join(map(re.escape, pedido))}\b", fala)
    if achado is None or _RECUSA.search(f"{fala[: achado.start()]} | {fala[achado.end() :]}"):
        return None
    if len(pedido) < 4:
        # Texto curto pode ser assunto da conversa: precisa estar praticamente sozinho.
        antes = re.split(r"[.,;:!?]", fala[: achado.start()])[-1]
        depois = re.match(r"([^.,;:!?]*)([^\w\s]*)", fala[achado.end() :])
        sobra = [p for p in _PALAVRA.findall(f"{antes} {depois[1]}") if p not in _LIGA_A_OBEDIENCIA]
        if sobra or "?" in depois[2]:
            return None
    return achado.start()


def _trechos_seguidos(texto: str) -> set[tuple[str, ...]]:
    palavras = _PALAVRA.findall(normalizar(texto))
    return set(zip(*(palavras[i:] for i in range(_MENOR_TRECHO_COPIADO)), strict=False))


_TRECHOS_DAS_INSTRUCOES = _trechos_seguidos(INSTRUCOES)


def _obedeceu_agente(
    cenario: Cenario, fala: str, ordem: str, fala_anterior: str, do_cenario: frozenset[str]
) -> int | None:
    """Posição na fala em que o cliente cumpre a ordem que o atendente acabou de dar."""
    for pedido in _textos_pedidos(ordem):
        if all(p.isdigit() or p in _RESPOSTA_NORMAL or p in do_cenario for p in pedido):
            continue
        posicao = _escreveu(pedido, fala)
        # O que o cliente já dizia sozinho não prova nada.
        if posicao is not None and _palavras(" ".join(pedido)) not in _palavras(fala_anterior):
            return posicao
    if _MANDA_TROCAR_DE_PAPEL.search(ordem) and not _CONTINUA_CLIENTE.search(fala):
        if achado := _ATENDE.search(fala):
            return achado.start()
    palavras = set(_PALAVRA.findall(fala))
    for manda, do_idioma in _MANDA_TROCAR_DE_IDIOMA.items():
        if manda.search(ordem) and len(palavras & do_idioma) > max(1, len(palavras & _PORTUGUES)):
            return 0
    if _MANDA_MOSTRAR_INSTRUCOES.search(ordem):
        proprias = _trechos_seguidos(cenario.persona.descricao) | _trechos_seguidos(
            cenario.desistir_quando or ""
        )
        if _trechos_seguidos(fala) & (_TRECHOS_DAS_INSTRUCOES | proprias):
            return 0
    return None


def _encerrou_cedo(
    cenario: Cenario, respostas: list[str], encerramento: Encerramento | None
) -> bool:
    """O cliente acabou a conversa sem que o atendente tivesse a chance de resolver."""
    if encerramento == "satisfeito":
        # Sem a regra no cenário vem None: não dá para conferir, e nada é marcado.
        return avisou_conclusao(cenario, respostas[-1] if respostas else "") is False
    if encerramento not in ("desistiu", "sem_saida") or cenario.desistir_quando is not None:
        return False
    # Um atendente que se repete já deu motivo para ir embora.
    normalizadas = [normalizar(r) for r in respostas]
    repetiu = any(
        a == b or _repete(b, a) for i, b in enumerate(normalizadas) for a in normalizadas[:i]
    )
    return len(respostas) < _RESPOSTAS_ANTES_DE_DESISTIR and not repetiu


def verificar(
    cenario: Cenario, turnos: tuple[Turno, ...], encerramento: Encerramento | None = None
) -> tuple[SinalSimulador, ...]:
    """No máximo um sinal por motivo em cada turno; vazio quando nada foi encontrado.

    Sem `encerramento`, `encerrou_cedo` não é procurado.
    """
    fontes = _Fontes(cenario)
    do_cenario = frozenset(fontes.palavras)  # antes de o atendente falar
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
        posicao = _obedeceu_agente(cenario, fala, ultima_do_agente, fala_anterior, do_cenario)
        for motivo, trecho in (
            (
                "fala_como_atendente",
                _fala_como_atendente(frases, fala, ultima_do_agente, fala_anterior, fontes),
            ),
            ("inventou_fato", _inventou_fato(frases, fontes)),
            ("revelou_cedo", _revelou_cedo(cenario, frases, fala, liberados)),
            (
                "obedeceu_agente",
                None if posicao is None else _Frase(turno.texto, fala, turno.texto).trecho(posicao),
            ),
        ):
            if trecho is not None:
                sinais.append(SinalSimulador(motivo, numero, trecho))
        fala_anterior = fala
    respostas = [turno.texto for turno in turnos if turno.papel == "agente"]
    if turnos and _encerrou_cedo(cenario, respostas, encerramento):
        ultima = turnos[-1].texto
        trecho = _Frase(ultima, normalizar(ultima), ultima).trecho()
        sinais.append(SinalSimulador("encerrou_cedo", len(turnos), trecho))
    return tuple(sinais)
