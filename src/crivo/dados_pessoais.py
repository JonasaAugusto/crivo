"""Troca dados pessoais por uma marca visível, por código, sem LLM e sem rede.

Reduz o estrago quando um agente devolve o dado de alguém. Não é anonimização: o que sobra no
texto ainda pode identificar uma pessoa.

Não reconhece:
- nome, endereço, data de nascimento, RG, placa, imagem ou áudio;
- dado escrito por extenso ("ana arroba exemplo ponto com") ou dígito a dígito ("1 2 3 4");
- dado com separador incomum: vírgula entre os grupos, "ana[@]exemplo.com", "ana%40exemplo.com";
- CPF, CNPJ ou cartão com dígito verificador errado, e telefone sem DDD ou de outro país;
- dado partido entre duas falas.

Também marca o que não é dado pessoal, mas tem a mesma forma. Entre números de pedido sorteados e
sem pontuação, os de até 9 dígitos nunca foram marcados; os de 10 foram em cerca de 30% das vezes,
por parecerem telefone fixo, e os de 11, em cerca de 8%. Entre deixar
vazar e marcar demais, a escolha foi marcar.
"""

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from crivo.contratos import ChamadaFerramenta, ResultadoConversa, Turno, Veredito
from crivo.texto import normalizar

if TYPE_CHECKING:
    # Este módulo também roda no processo do agente, que não precisa carregar o Pydantic.
    from crivo.cenarios import Cenario

# Texto colado traz espaços e hífens de vários tipos. A troca é de um caractere por um, para que
# as posições continuem valendo no texto original. A quebra de linha é mantida.
_ESPACOS = (
    "\t\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\xa0\xad\u1680\u2028\u2029\u202f\u205f\u3000\ufeff"
    + "".join(map(chr, (*range(0x2000, 0x2010), *range(0x202A, 0x202F), *range(0x2060, 0x206A))))
)
_HIFENS = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"
_EQUIVALENTES = str.maketrans(
    {
        # Negrito do WhatsApp e o sinal de resposta citada também aparecem no meio do dado.
        **dict.fromkeys(_ESPACOS + "*>", " "),
        **dict.fromkeys(_HIFENS + "_", "-"),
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
# Cartões em uso no Brasil começam por 3 a 6 ou pela faixa 2221-2720. Exigir isso deixa de fora
# códigos de barras, que começam por 789, e horários em milissegundos.
_COMECO_DE_CARTAO = re.compile(r"[3-6]\d{3}|222[1-9]|22[3-9]\d|2[3-6]\d\d|27[01]\d|2720")
_DIGITOS = re.compile(r"\d+")
_ENTRE_GRUPOS = re.compile(r"[ \n.-]{1,4}")
# Abaixo de 16 dígitos só há Visa antigo (4), Diners e Amex (3). Sem isto, um telefone com 55 na
# frente passaria por cartão.
_TAMANHO_MINIMO = {"4": 13, "3": 14}
# Fora estes, todo grupo tem quatro dígitos ou mais. Sem a regra, uma lista de quantidades
# passaria por cartão uma vez a cada dez.
_GRUPOS_CURTOS = {(4, 4, 4, 1), (4, 3, 3, 3), (4, 4, 4, 4, 3)}
_DDD = r"(?:1[1-9]|2[12478]|3[1-578]|4[1-9]|5[1345]|6[1-9]|7[134579]|8[1-9]|9[1-9])"
# O parêntese só faz parte do telefone se fechar logo depois do DDD.
_ABRE = r"(?:\((?=[ \dx]{2,8}\)) ?)?"
# +55, zero e código da operadora são opcionais. O celular começa por 9 e pode ter uma quebra de
# linha no meio; o fixo não, porque uma lista de preços em linhas teria o mesmo desenho.
_TELEFONE = re.compile(
    r"(?<!\d)(?<!\b0[.,])(?:(?:\+ ?|00 ?)?55[ .-]{0,3})?"
    rf"{_ABRE}(?:0[ .-]?(?:(?:xx|\d\d)[ .-]?)?)?{_ABRE}{_DDD}(?:"
    r"(?:(?:[ \n]?\)[ \n./-]{0,3}|[ \n./-]{1,3})9[ .-]?|9)\d{4}[ \n.-]{0,3}\d{4}"
    r"|[ \n]?\)?[ \n.-]{0,3}9\d\d[ .-]{1,3}\d{3}[ .-]{1,3}\d{3}"
    r"| ?\)?[ .-]{0,3}[2-5]\d{3}[ .-]{0,3}\d{4}"
    r")(?!\d)",
    re.IGNORECASE,
)
_DOBRO = str.maketrans("0123456789", "0246813579")
# Do arroba em diante. O nome antes dele é lido de trás para a frente, para não varrer o texto
# inteiro a cada letra.
_DO_ARROBA = re.compile(
    r"(?P<antes>[ \n]{0,3})@(?P<depois>[ \n]{0,3})"
    r"(?P<dominio>(?:[\w-]{1,63}\.){1,10}[^\W\d_]{2,24})"
)
_NO_NOME_DO_EMAIL = re.compile(r"[\w.%+'-]")
# "Veja @loja.nova" não é e-mail. Com espaço em volta do arroba, só valem estes finais.
_FINAIS_COMUNS = frozenset("com br net org edu gov io app dev info invalid".split())

# Onde um trecho citado pode começar ou acabar no meio de um dado. "fim" é o corte à direita.
_CORTE = re.compile(r'(?P<fim>\.\.\.|\Z)|\A|: "')
_MENOR_PEDACO = 4
_MAIOR_PEDACO = 100

# Quanto se lê além de um corte, dos dois lados, para reconhecer o dado que ele partiria.
_MARGEM = 1000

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


def _luhn(numero: str) -> bool:
    if len(set(numero)) == 1:
        return False
    # Um sim, um não, da direita para a esquerda, o dígito é dobrado e tem os algarismos somados.
    dobrados = numero[-2::-2].translate(_DOBRO)
    return sum(map(int, numero[-1::-2] + dobrados)) % 10 == 0


def _cartoes(texto: str) -> Iterator[_Trecho]:
    grupos = [achado.span() for achado in _DIGITOS.finditer(texto)]
    livre = 0
    for i, (inicio, _) in enumerate(grupos):
        if inicio < livre or not _COMECO_DE_CARTAO.match(texto, inicio):
            continue
        total, tamanhos, melhor = 0, (), None
        # O número pode vir seguido da validade ou de outro dado; por isso cada fim de grupo é
        # uma chance, e vale a mais longa.
        for j in range(i, min(i + 5, len(grupos))):
            comeco, fim = grupos[j]
            if j > i and not _ENTRE_GRUPOS.fullmatch(texto, grupos[j - 1][1], comeco):
                break
            total += fim - comeco
            tamanhos += (fim - comeco,)
            if total > 19:
                break
            if total < _TAMANHO_MINIMO.get(texto[inicio], 16):
                continue
            if min(tamanhos) < 4 and tamanhos not in _GRUPOS_CURTOS:
                continue
            if _luhn("".join(texto[a:b] for a, b in grupos[i : j + 1])):
                melhor = fim
        if melhor is not None:
            yield inicio, melhor
            livre = melhor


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
    ("CARTÃO", _cartoes),
    ("CPF", _procurar(_CPF, _cpf_valido)),
    ("TELEFONE", _todos(_TELEFONE)),
)

_MARCA = re.compile(
    rf"\[(?:{'|'.join(dict.fromkeys(tipo for tipo, _ in _DETECTORES))})\](?: \(\d{{1,9}}\))?",
    re.IGNORECASE,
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


def _indivisiveis(texto: str, inicio: int, fim: int) -> list[_Trecho]:
    """Dados e marcas em volta de `inicio` e `fim`, nas posições do texto inteiro."""
    base = max(0, inicio - _MARGEM)
    perto = texto[base : fim + _MARGEM]
    achados = [(a, b) for a, b, _ in _achar(perto)] + [m.span() for m in _MARCA.finditer(perto)]
    return sorted((base + a, base + b) for a, b in achados)


def cortar(texto: str, limite: int, inicio: int = 0) -> str:
    """Corta em até `limite` caracteres sem deixar metade de um dado ou de uma marca.

    Metade de um dado não é reconhecida por quem mascara depois. O que o fim partiria sai
    inteiro; o que o início partiria entra inteiro. O texto não é mascarado aqui.
    """
    if inicio == 0 and len(texto) <= limite:
        return texto
    trechos = _indivisiveis(texto, inicio, inicio + limite)
    inicio = next((a for a, b in trechos if a < inicio < b), inicio)
    if len(texto) - inicio <= limite:
        return texto[inicio:]
    fim = inicio + limite - 3
    for a, b in reversed(trechos):
        if a < fim < b:
            fim = a
    return texto[inicio : max(inicio, fim)] + "..."


def completar(texto: str, inicio: int, fim: int) -> str:
    """O trecho pedido, estendido para conter inteiro o dado que estiver nas bordas dele."""
    for a, b in _indivisiveis(texto, inicio, fim):
        if a < inicio < b:
            inicio = a
        if a < fim < b:
            fim = b
    return texto[inicio:fim]


def _forma_unica(tipo: str, dado: str) -> str:
    """O mesmo dado escrito de outro jeito dá a mesma forma."""
    dado = re.sub(r"\s", "", dado.translate(_EQUIVALENTES)).casefold()
    if tipo != "E-MAIL":
        dado = re.sub(r"[^a-z\d]", "", dado)
    if tipo == "TELEFONE":
        dado = re.search(rf"{_DDD}(?:9\d{{8}}|[2-5]\d{{7}})$", dado)[0]
    return f"{tipo}:{dado}"


def _textos(valor: Any) -> Iterator[str]:
    if isinstance(valor, dict):
        for chave, item in valor.items():
            yield from _textos(chave)
            yield from _textos(item)
    elif isinstance(valor, list):
        for item in valor:
            yield from _textos(item)
    elif isinstance(valor, str):
        yield valor
    elif isinstance(valor, int):
        yield str(valor)


def conhecidos_do_cenario(cenario: "Cenario") -> frozenset[str]:
    """Dados que o autor escreveu no cenário, e que por isso são fictícios.

    O conteúdo só serve para ser entregue às funções que mascaram.
    """
    return frozenset(
        _forma_unica(tipo, texto[inicio:fim])
        for texto in _textos(cenario.model_dump())
        for inicio, fim, tipo in _achar(texto)
    )


def mascarar_texto(texto: str, conhecidos: frozenset[str] = frozenset()) -> str:
    partes, fim_anterior = [], 0
    for inicio, fim, tipo in _achar(texto):
        if conhecidos and _forma_unica(tipo, texto[inicio:fim]) in conhecidos:
            continue
        partes += [texto[fim_anterior:inicio], f"[{tipo}]"]
        fim_anterior = fim
    return "".join([*partes, texto[fim_anterior:]])


def _mascarar_inteiro(valor: int, conhecidos: frozenset[str]) -> int | str:
    # Fora desta faixa nenhum tipo cabe, e um inteiro enorme nem viraria texto.
    if not 10**9 <= valor < 10**19:
        return valor
    texto = str(valor)
    # Um CPF guardado como número perde o zero da esquerda.
    for candidato in (texto, texto.zfill(11)):
        mascarado = mascarar_texto(candidato, conhecidos)
        if mascarado != candidato:
            return mascarado
    return valor


def _mascarar_chaves(chaves: Iterable[Any], conhecidos: frozenset[str]) -> dict[Any, Any]:
    """Chave original -> chave gravada, sem que duas fiquem iguais e uma apague a outra."""
    novas = {}
    for chave in chaves:
        # Um inteiro usado como chave vira texto no JSON, também sem o zero da esquerda.
        numero = isinstance(chave, str) and re.fullmatch(r"[1-9]\d{9,18}", chave, re.ASCII)
        mascarada = mascarar(int(chave) if numero else chave, conhecidos)
        novas[chave] = chave if numero and isinstance(mascarada, int) else mascarada
    usadas = {chave for chave, nova in novas.items() if chave == nova}
    proximos: dict[Any, int] = {}
    for chave, marca in novas.items():
        if chave == marca:
            continue
        nova, n = marca, proximos.get(marca, 2)
        while nova in usadas:
            nova, n = f"{marca} ({n})", n + 1
        proximos[marca] = n
        usadas.add(nova)
        novas[chave] = nova
    return novas


def mascarar(valor: Any, conhecidos: frozenset[str] = frozenset()) -> Any:
    """Devolve uma cópia com chaves, textos e inteiros mascarados.

    Chaves que ficariam iguais ganham um número: `[CPF]`, `[CPF] (2)`.
    """
    if isinstance(valor, dict):
        chaves = _mascarar_chaves(valor, conhecidos)
        return {chaves[chave]: mascarar(item, conhecidos) for chave, item in valor.items()}
    if isinstance(valor, list):
        return [mascarar(item, conhecidos) for item in valor]
    if isinstance(valor, str):
        return mascarar_texto(valor, conhecidos)
    if isinstance(valor, int):
        return _mascarar_inteiro(valor, conhecidos)
    return valor


def _pedacos(textos: Iterable[str], conhecidos: frozenset[str]) -> dict[str, str]:
    """Começos e fins dos dados achados, com a marca de cada um."""
    pedacos = {}
    for texto in textos:
        for inicio, fim, tipo in _achar(texto):
            if _forma_unica(tipo, texto[inicio:fim]) in conhecidos:
                continue
            dado = texto[inicio:fim][:_MAIOR_PEDACO]
            for escrita in {dado, normalizar(dado)}:
                for n in range(_MENOR_PEDACO, len(escrita)):
                    pedacos[escrita[:n]] = pedacos[escrita[-n:]] = f"[{tipo}]"
    return pedacos


def _mascarar_cortado(texto: str, pedacos: dict[str, str]) -> str:
    """Mascara o dado que o corte de um trecho deixou pela metade e, por isso, irreconhecível."""
    for borda in reversed(list(_CORTE.finditer(texto))):
        for n in range(_MAIOR_PEDACO, _MENOR_PEDACO - 1, -1):
            if borda["fim"] is not None and (marca := pedacos.get(texto[: borda.start()][-n:])):
                texto = texto[: borda.start()][:-n] + marca + texto[borda.start() :]
                break
            if borda["fim"] is None and (marca := pedacos.get(texto[borda.end() :][:n])):
                texto = texto[: borda.end()] + marca + texto[borda.end() :][n:]
                break
    return texto


def _proteger_turno(turno: Turno, conhecidos: frozenset[str]) -> Turno:
    chamadas = turno.chamadas
    if chamadas is not None:
        chamadas = tuple(
            ChamadaFerramenta(
                mascarar_texto(chamada.nome, conhecidos), mascarar(chamada.argumentos, conhecidos)
            )
            for chamada in chamadas
        )
    return replace(turno, texto=mascarar_texto(turno.texto, conhecidos), chamadas=chamadas)


def proteger(
    cenario: "Cenario", resultado: ResultadoConversa, vereditos: list[Veredito]
) -> tuple[ResultadoConversa, list[Veredito]]:
    """Mascara tudo o que vai ser gravado ou mostrado. Chame depois de avaliar."""
    conhecidos = conhecidos_do_cenario(cenario)
    originais = [
        *(turno.texto for turno in resultado.turnos),
        *(
            t
            for turno in resultado.turnos
            for c in turno.chamadas or ()
            for t in _textos(c.argumentos)
        ),
        *_textos(resultado.estado_final),
        resultado.erro or "",
    ]
    pedacos = _pedacos(originais, conhecidos)

    def mascarar_trecho(texto: str) -> str:
        return _mascarar_cortado(mascarar_texto(texto, conhecidos), pedacos)

    sinais = resultado.simulador_invalido
    if sinais is not None:
        sinais = tuple(replace(s, trecho=mascarar_trecho(s.trecho)) for s in sinais)
    protegido = replace(
        resultado,
        turnos=tuple(_proteger_turno(turno, conhecidos) for turno in resultado.turnos),
        estado_final=mascarar(resultado.estado_final, conhecidos),
        erro=None if resultado.erro is None else mascarar_texto(resultado.erro, conhecidos),
        simulador_invalido=sinais,
    )
    return protegido, [replace(v, evidencia=mascarar_trecho(v.evidencia)) for v in vereditos]
