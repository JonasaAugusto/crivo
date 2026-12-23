"""Preços por modelo, custo de uma chamada e o pior caso dela, sempre em Decimal."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Context, Decimal
from pathlib import Path
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, ValidationError

from crivo.contratos import MODELO_ROTEIRO
from crivo.yaml_seguro import ErroYaml, ler_mapa

MAXIMO_TOKENS = 2**31 - 1  # INTEGER do PostgreSQL
PRECO_MAXIMO = Decimal(1_000_000)
TETO_MAXIMO = Decimal(1_000_000_000)
CASAS = 8  # as mesmas da coluna NUMERIC(20, 8)
# Um float guarda até 15 algarismos sem alterar nenhum. Com mais, o número do YAML e o mesmo
# preço escrito como texto poderiam ser diferentes.
_ALGARISMOS = 15
_MILHAO = Decimal(1_000_000)
_CENTAVO_MINIMO = Decimal(1).scaleb(-CASAS)
# Precisão de sobra para o produto de 15 por 10 algarismos; o que exceder arredonda para cima.
_CONTEXTO = Context(prec=60, rounding=ROUND_CEILING)
_NUMERO = re.compile(r"[0-9]+(\.[0-9]+)?")


class ErroPrecos(Exception):
    """A mensagem está pronta para o usuário."""


@dataclass(frozen=True)
class Preco:
    entrada_por_milhao: Decimal
    saida_por_milhao: Decimal

    @property
    def gratuito(self) -> bool:
        return self.entrada_por_milhao == 0 and self.saida_por_milhao == 0


def _ler_preco(valor: Any) -> Decimal:
    if isinstance(valor, str) and _NUMERO.fullmatch(valor):
        preco = Decimal(valor)
    elif isinstance(valor, int | float) and not isinstance(valor, bool):
        # repr do float é o menor texto que o representa: 0.15 vira 0.15, e não 0.1499999...
        preco = Decimal(valor) if isinstance(valor, int) else Decimal(repr(valor))
    else:
        raise ValueError("deve ser um número com ponto decimal, como 0.15")
    if not preco.is_finite() or preco < 0:
        raise ValueError("deve ser um número finito, maior ou igual a zero")
    if preco > PRECO_MAXIMO:
        raise ValueError(f"valor alto demais; o limite é {PRECO_MAXIMO} por milhão de tokens")
    if len("".join(map(str, preco.as_tuple().digits)).strip("0")) > _ALGARISMOS:
        raise ValueError(f"tem algarismos demais; o limite é {_ALGARISMOS}")
    return preco


def _ler_moeda(valor: Any) -> str:
    if not isinstance(valor, str) or not re.fullmatch("[A-Z]{3}", valor):
        raise ValueError("deve ter três letras maiúsculas, como USD ou BRL")
    return valor


def _conferir_nome(nome: str) -> str:
    if not nome or nome != nome.strip() or not nome.isprintable():
        raise ValueError("nome de modelo vazio, com espaço nas pontas ou caractere invisível")
    if nome == MODELO_ROTEIRO:
        raise ValueError(f"{MODELO_ROTEIRO} é reservado ao cliente simulado sem LLM")
    return nome


_Valor = Annotated[Decimal, BeforeValidator(_ler_preco)]


class _Estrito(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _PrecoLido(_Estrito):
    entrada_por_milhao: _Valor
    saida_por_milhao: _Valor


class _TabelaLida(_Estrito):
    moeda: Annotated[str, BeforeValidator(_ler_moeda)]
    modelos: dict[Annotated[str, AfterValidator(_conferir_nome)], _PrecoLido]


_MENSAGENS = {
    "missing": "campo obrigatório ausente",
    "extra_forbidden": "campo desconhecido",
    "string_type": "o nome precisa ser um texto; use aspas",
    "dict_type": "deve ser um mapa (campo: valor)",
    "model_type": "deve ser um mapa (campo: valor)",
}


def _imprimivel(valor: Any) -> str:
    texto = str(valor)
    return texto if texto.isprintable() else ascii(texto)


def _traduzir(erro: Any) -> str:
    partes = [_imprimivel(parte) for parte in erro["loc"] if parte != "[key]"]
    if partes[0] == "modelos" and len(partes) > 1:
        onde = f"modelo {partes[1]}" + "".join(f", campo {parte}" for parte in partes[2:])
    else:
        onde = f"campo {partes[0]}"
    if erro["type"] == "value_error":
        return f"{onde}: {erro['ctx']['error']}"
    return f"{onde}: {_MENSAGENS.get(erro['type'], 'valor não aceito')}"


@dataclass(frozen=True)
class TabelaPrecos:
    moeda: str
    modelos: Mapping[str, Preco]
    # Só para as mensagens; não é gravado.
    arquivo: str | None = field(default=None, compare=False)

    def para_json(self) -> dict[str, Any]:
        """Valores em texto: um número JSON poderia voltar arredondado."""
        return {
            "moeda": self.moeda,
            "modelos": {
                nome: {campo: format(valor, "f") for campo, valor in vars(preco).items()}
                for nome, preco in self.modelos.items()
            },
        }

    @classmethod
    def de_json(cls, dados: Any) -> "TabelaPrecos":
        return _montar(dados, "tabela de preços gravada", None)


def _montar(dados: Any, origem: str, arquivo: str | None) -> TabelaPrecos:
    if not isinstance(dados, dict):
        raise ErroPrecos(f"{origem}: deve ser um mapa (campo: valor)")
    try:
        lida = _TabelaLida.model_validate(dados)
    except ValidationError as erro:
        problemas = "\n".join(f"  {_traduzir(e)}" for e in erro.errors())
        raise ErroPrecos(f"{origem}:\n{problemas}") from erro
    modelos = {nome: Preco(**dict(preco)) for nome, preco in lida.modelos.items()}
    return TabelaPrecos(lida.moeda, modelos, arquivo)


def carregar_precos(caminho: Path) -> TabelaPrecos:
    try:
        dados = ler_mapa(caminho)
    except ErroYaml as erro:
        raise ErroPrecos(f"{caminho}: {erro}") from erro
    return _montar(dados, str(caminho), str(caminho))


def calcular_custo(preco: Preco, entrada: int, saida: int) -> Decimal:
    """Custo com 8 casas, arredondado para cima, como o pior caso.

    Com o mesmo arredondamento, um uso dentro dos máximos nunca custa mais que a reserva.
    """
    parcelas = _CONTEXTO.add(
        _CONTEXTO.multiply(preco.entrada_por_milhao, Decimal(entrada)),
        _CONTEXTO.multiply(preco.saida_por_milhao, Decimal(saida)),
    )
    return _CONTEXTO.quantize(_CONTEXTO.divide(parcelas, _MILHAO), _CENTAVO_MINIMO)


@dataclass(frozen=True)
class PerfilChamada:
    """O que foi declarado sobre as chamadas de um papel. Sem modelo, nada é prometido."""

    modelo: str | None = None
    preco: Preco | None = None
    max_entrada: int | None = None
    max_saida: int | None = None

    def pior_caso(self) -> Decimal:
        if self.preco is None or self.preco.gratuito:
            return Decimal(0)
        if self.max_entrada is None or self.max_saida is None:
            raise ErroPrecos(f"O modelo {self.modelo} é pago e está sem os máximos de tokens.")
        return calcular_custo(self.preco, self.max_entrada, self.max_saida)


# O cliente por roteiro não usa LLM: custo zero conhecido, e não desconhecido.
PERFIL_ROTEIRO = PerfilChamada(MODELO_ROTEIRO, Preco(Decimal(0), Decimal(0)), 0, 0)


def _conferir_teto(teto: Decimal) -> None:
    if not teto.is_finite() or teto <= 0:
        raise ErroPrecos("O teto precisa ser um valor maior que zero.")
    if teto > TETO_MAXIMO:
        raise ErroPrecos(f"O teto é alto demais; o limite é {TETO_MAXIMO}.")
    # O banco arredondaria o excesso, e o teto gravado poderia ficar maior que o pedido.
    if teto != _CONTEXTO.quantize(teto, _CENTAVO_MINIMO):
        raise ErroPrecos(f"O teto aceita no máximo {CASAS} casas decimais.")


def conferir_declaracao(
    *,
    modelo: str | None,
    max_entrada: int | None,
    max_saida: int | None,
    tabela: TabelaPrecos | None,
    teto: Decimal | None,
    papel: str = "agente",
) -> PerfilChamada:
    """Recusa o que deixaria o gasto sem controle, antes de qualquer gravação.

    `papel` diz, nas mensagens, de quem é o modelo a corrigir.
    """
    if teto is not None:
        _conferir_teto(teto)
    maximos = {"entrada": max_entrada, "saída": max_saida}
    for nome, maximo in maximos.items():
        if maximo is not None and not 1 <= maximo <= MAXIMO_TOKENS:
            raise ErroPrecos(
                f"O máximo de tokens de {nome} do {papel} deve ficar entre 1 e {MAXIMO_TOKENS}."
            )
    if modelo is None:
        if teto is not None:
            raise ErroPrecos(
                f"O teto exige declarar o modelo do {papel}: sem ele, o custo é desconhecido e o "
                "Crivo não consegue controlá-lo."
            )
        if any(maximo is not None for maximo in maximos.values()):
            raise ErroPrecos(f"Os máximos de tokens exigem declarar o modelo do {papel}.")
        return PerfilChamada()

    preco = tabela.modelos.get(modelo) if tabela else None
    if preco is None:
        if tabela is None:
            onde = f"Informe um arquivo de preços que inclua o modelo do {papel}"
        else:
            onde = f"Inclua o modelo do {papel} em {tabela.arquivo or 'um arquivo de preços'}"
        raise ErroPrecos(
            f"O modelo {_imprimivel(modelo)} não tem preço cadastrado. {onde}; "
            "se for gratuito, use preço 0."
        )
    if not preco.gratuito:
        faltam = ["o teto de custo"] if teto is None else []
        faltam += [f"o máximo de tokens de {n}" for n, maximo in maximos.items() if maximo is None]
        if faltam:
            raise ErroPrecos(
                f"O modelo {modelo}, do {papel}, é pago. Informe também: {', '.join(faltam)}."
            )
    return PerfilChamada(modelo, preco, max_entrada, max_saida)
