"""Troca dados pessoais por uma marca visível, por código, sem LLM e sem rede.

Reduz o estrago quando um agente devolve o dado de alguém. Não é anonimização: o que sobra no
texto ainda pode identificar uma pessoa.

Não reconhece:
- nome, endereço, data de nascimento, RG, placa, imagem ou áudio;
- dado escrito por extenso ("ana arroba exemplo ponto com") ou dígito a dígito ("1 2 3 4");
- CPF, CNPJ ou cartão com dígito verificador errado, e telefone sem DDD ou de outro país;
- dado partido entre duas falas ou usado como chave de um dicionário.

Também marca o que não é dado pessoal, mas tem a mesma forma: um número de pedido de 11 dígitos
pode parecer celular ou CPF. Entre deixar vazar e marcar demais, a escolha foi marcar.
"""

import re
from collections.abc import Callable, Iterator

# Texto colado traz espaços e hífens de vários tipos. A troca é de um caractere por um, para que
# as posições continuem valendo no texto original. A quebra de linha é mantida.
_ESPACOS = (
    "\t\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\xa0\xad\u1680\u2028\u2029\u202f\u205f\u3000\ufeff"
    + "".join(map(chr, (*range(0x2000, 0x2010), *range(0x202A, 0x202F), *range(0x2060, 0x206A))))
)
_HIFENS = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"
_EQUIVALENTES = str.maketrans(
    {
        **dict.fromkeys(_ESPACOS, " "),
        **dict.fromkeys(_HIFENS, "-"),
        "\uff20": "@",
        **{chr(0xFF10 + i): str(i) for i in range(10)},
    }
)
_SEPARADOR = r"[ \n./-]{0,4}"

# Toda repetição tem limite, para que um texto hostil não deixe a busca lenta.
_CPF = re.compile(rf"(?<!\d)\d{{3}}{_SEPARADOR}\d{{3}}{_SEPARADOR}\d{{3}}{_SEPARADOR}\d{{2}}(?!\d)")
_CNPJ = re.compile(
    rf"(?<!\d)\d{{2}}{_SEPARADOR}\d{{3}}{_SEPARADOR}\d{{3}}{_SEPARADOR}\d{{4}}{_SEPARADOR}\d{{2}}"
    r"(?!\d)"
)
# Desde 2026 o CNPJ aceita letras nas 12 primeiras posições. Só pode estar colado a outra letra
# quando ela é da própria palavra CNPJ.
_CNPJ_ALFANUMERICO = re.compile(
    rf"(?:(?<![a-z\d])|(?<=cnpj))[a-z\d]{{2}}{_SEPARADOR}[a-z\d]{{3}}{_SEPARADOR}[a-z\d]{{3}}"
    rf"{_SEPARADOR}[a-z\d]{{4}}{_SEPARADOR}\d{{2}}(?![a-z\d])",
    re.ASCII | re.IGNORECASE,
)

_UUID = re.compile(
    r"[\da-f]{8}[ \n]{0,3}-[ \n]{0,3}(?:[\da-f]{4}[ \n]{0,3}-[ \n]{0,3}){3}[\da-f]{12}",
    re.ASCII | re.IGNORECASE,
)
# Sem os hífens, 32 letras e números também podem ser um código qualquer. Só valem as posições
# fixas da versão 4, que é a das chaves aleatórias.
_UUID_SEM_HIFEN = re.compile(
    r"(?<![\da-z])[\da-f]{8}[ \n]{0,3}[\da-f]{4}[ \n]{0,3}4[\da-f]{3}[ \n]{0,3}[89ab][\da-f]{3}"
    r"[ \n]{0,3}[\da-f]{12}(?![\da-z])",
    re.ASCII | re.IGNORECASE,
)
# Do arroba em diante. O nome antes dele é lido de trás para a frente, para não varrer o texto
# inteiro a cada letra.
_DO_ARROBA = re.compile(
    r"(?P<antes>[ \n]{0,3})@(?P<depois>[ \n]{0,3})"
    r"(?P<dominio>(?:[\w-]{1,63}\.){1,10}[^\W\d_]{2,24})"
)
_NO_NOME_DO_EMAIL = re.compile(r"[\w.%+'-]")
# "Veja @loja.nova" não é e-mail. Com espaço em volta do arroba, só valem estes finais.
_FINAIS_COMUNS = frozenset("com br net org edu gov io app dev info invalid".split())

_Trecho = tuple[int, int]
_Detector = Callable[[str], Iterator[_Trecho]]


def _so_digitos(texto: str) -> str:
    return re.sub(r"\D", "", texto)


def _digito_modulo_11(valores: list[int], maior_peso: int) -> int:
    """Dígito verificador da Receita: pesos de 2 a `maior_peso`, da direita para a esquerda."""
    soma = sum(v * (2 + i % (maior_peso - 1)) for i, v in enumerate(reversed(valores)))
    resto = soma % 11
    return 0 if resto < 2 else 11 - resto


def _verificadores_conferem(valores: list[int], maior_peso: int) -> bool:
    if len(set(valores)) == 1:  # 111.111.111-11 passa na conta, mas não existe
        return False
    return all(_digito_modulo_11(valores[:n], maior_peso) == valores[n] for n in (-2, -1))


def _cpf_valido(texto: str) -> bool:
    return _verificadores_conferem([int(c) for c in _so_digitos(texto)], 11)


def _cnpj_valido(texto: str) -> bool:
    # Palavras comuns seguidas de um número, como "eu vou com dois 35", têm o mesmo desenho.
    if "/" not in texto and not re.search(r"\d", texto[:-4]):
        return False
    caracteres = re.sub(r"[^A-Z\d]", "", texto.upper())
    return _verificadores_conferem([ord(c) - ord("0") for c in caracteres], 9)


def _procurar(padrao: re.Pattern[str], valido: Callable[[str], bool]) -> _Detector:
    def detectar(texto: str) -> Iterator[_Trecho]:
        posicao = 0
        while achado := padrao.search(texto, posicao):
            if valido(achado[0]):
                yield achado.span()
                posicao = achado.end()
            else:
                # Um dado válido pode começar dentro do que foi recusado.
                posicao = achado.start() + 1

    return detectar


def _todos(padrao: re.Pattern[str]) -> _Detector:
    return lambda texto: (achado.span() for achado in padrao.finditer(texto))


def _emails(texto: str) -> Iterator[_Trecho]:
    livre = 0
    for achado in _DO_ARROBA.finditer(texto):
        if achado["antes"] or achado["depois"]:
            partes = achado["dominio"].lower().split(".")[1:]
            if _FINAIS_COMUNS.isdisjoint(partes):
                continue
        inicio = achado.start()
        while inicio > livre and _NO_NOME_DO_EMAIL.match(texto[inicio - 1]):
            inicio -= 1
        while inicio < achado.start() and texto[inicio] in ".-'":
            inicio += 1
        if inicio < achado.start():
            yield inicio, achado.end()
            livre = achado.end()


# A ordem importa: o que um tipo acha não é visto pelos seguintes.
_DETECTORES: tuple[tuple[str, _Detector], ...] = (
    ("E-MAIL", _emails),
    ("CHAVE PIX", _todos(_UUID)),
    ("CHAVE PIX", _todos(_UUID_SEM_HIFEN)),
    ("CNPJ", _procurar(_CNPJ, _cnpj_valido)),
    ("CNPJ", _procurar(_CNPJ_ALFANUMERICO, _cnpj_valido)),
    ("CPF", _procurar(_CPF, _cpf_valido)),
)


def _achar(texto: str) -> list[tuple[int, int, str]]:
    """Trechos com dado pessoal, em ordem e sem sobreposição."""
    visto = texto.translate(_EQUIVALENTES)
    achados: list[tuple[int, int, str]] = []
    while True:
        antes = len(achados)
        for tipo, detectar in _DETECTORES:
            novos = list(detectar(visto))
            if not novos:
                continue
            partes, fim_anterior = [], 0
            for inicio, fim in novos:
                partes += [visto[fim_anterior:inicio], "\0" * (fim - inicio)]
                fim_anterior = fim
            visto = "".join([*partes, visto[fim_anterior:]])
            achados += [(inicio, fim, tipo) for inicio, fim in novos]
        # Tirar um dado pode deixar outro à mostra. Repetir garante que mascarar o resultado de
        # novo não muda nada.
        if len(achados) == antes:
            return sorted(achados)


def mascarar_texto(texto: str) -> str:
    partes, fim_anterior = [], 0
    for inicio, fim, tipo in _achar(texto):
        partes += [texto[fim_anterior:inicio], f"[{tipo}]"]
        fim_anterior = fim
    return "".join([*partes, texto[fim_anterior:]])
