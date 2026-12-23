"""Resumo da execução em texto. O que é desconhecido é dito, nunca vira zero."""

from decimal import Decimal

from crivo.banco.resumo import Resumo, UsoPapel

_ESTADOS = {
    "rodando": "rodando",
    "interrompida": "interrompida",
    "pausada_por_teto": "pausada por teto",
    "concluida": "concluída",
    "falhou": "falhou",
}
_PAPEIS = {"agente": "Agente", "simulador": "Cliente simulado", "juiz": "Juiz"}
_ROTEIRO = "roteiro"


def formatar_resumo(resumo: Resumo) -> str:
    comparacao = "B" in resumo.agentes
    linhas = [f"Execução {resumo.execucao_id}"]
    if resumo.rotulo:
        linhas.append(f"Rótulo: {_uma_linha(resumo.rotulo)}")
    linhas.append(f"Estado: {_ESTADOS.get(resumo.estado, resumo.estado)}")
    if resumo.motivo:
        linhas.append(f"Motivo: {_uma_linha(resumo.motivo)}")
    linhas.append(_andamento(resumo))
    if comparacao:
        linhas.append(f"Pares completos: {resumo.pares_completos} de {resumo.pares}")
    linhas.append(_gasto(resumo))
    if resumo.reservado:
        linhas.append(
            f"Reservado para chamadas em andamento: {_dinheiro(resumo.reservado, resumo.moeda)}"
        )
    for lado, agente in resumo.agentes.items():
        titulo = f"Versão {lado}" if comparacao else "Agente"
        linhas += ["", f"{titulo}: {_uma_linha(agente)}", f"  {_criterios(resumo.criterios[lado])}"]
        for uso in resumo.papeis:
            if uso.lado == lado:
                linhas += [f"  {linha}" for linha in _papel(uso, resumo.moeda)]
    return "\n".join(linhas)


def _andamento(resumo: Resumo) -> str:
    if resumo.concluidas < resumo.total:
        return f"Resultado parcial: {_inteiro(resumo.concluidas)} de {_conversas(resumo.total)}"
    if resumo.estado != "concluida":
        # Na execução migrada da fase 1 não se sabe quantas conversas estavam previstas.
        return f"Resultado parcial: {_conversas(resumo.concluidas)}"
    return f"Conversas: {_inteiro(resumo.concluidas)} de {_inteiro(resumo.total)}"


def _gasto(resumo: Resumo) -> str:
    teto = "sem teto" if resumo.teto is None else f"teto: {_dinheiro(resumo.teto, resumo.moeda)}"
    sem_custo = sum(uso.sem_custo for uso in resumo.papeis)
    chamadas = sum(uso.chamadas for uso in resumo.papeis)
    if not resumo.gasto and (sem_custo or not chamadas):
        # Nada foi contabilizado porque falta informação, não porque foi gratuito.
        return f"Gasto contabilizado: não informado; {teto}"
    falta = f" (custo {_falta(sem_custo, chamadas)})" if sem_custo else ""
    return f"Gasto contabilizado: {_dinheiro(resumo.gasto, resumo.moeda)}{falta}; {teto}"


def _criterios(contagem: tuple[int, int, int]) -> str:
    if not any(contagem):
        return "Critérios: nenhum avaliado"
    passaram, falharam, nao_avaliaveis = contagem
    return (
        f"Critérios: {_plural(passaram, 'passou', 'passaram')}, "
        f"{_plural(falharam, 'falhou', 'falharam')}, "
        f"{_plural(nao_avaliaveis, 'não avaliável', 'não avaliáveis')}"
    )


def _papel(uso: UsoPapel, moeda: str) -> list[str]:
    nome = _PAPEIS[uso.papel]
    chamadas = _plural(uso.chamadas, "chamada", "chamadas")
    if uso.modelos == (_ROTEIRO,) and not uso.custo and not uso.debitado_sem_confirmacao:
        return [f"{nome} (roteiro, sem LLM): {chamadas}"]
    modelos = ", ".join(
        "roteiro, sem LLM" if modelo == _ROTEIRO else _uma_linha(modelo) for modelo in uso.modelos
    )
    linhas = [
        f"{nome} ({modelos or 'modelo não informado'}): {chamadas}",
        f"  {_custo(uso, moeda)}",
        f"  {_tokens(uso)}",
        f"  {_latencia(uso)}",
    ]
    if uso.debitado_sem_confirmacao:
        valor = _dinheiro(uso.debitado_sem_confirmacao, moeda)
        linhas.insert(2, f"  debitado do teto sem confirmação de custo: {valor}")
    return linhas


def _custo(uso: UsoPapel, moeda: str) -> str:
    if uso.custo is None:
        return "custo não informado"
    falta = f" ({_falta(uso.sem_custo, uso.chamadas)})" if uso.sem_custo else ""
    return f"custo: {_dinheiro(uso.custo, moeda)}{falta}"


def _tokens(uso: UsoPapel) -> str:
    if uso.tokens_entrada is None and uso.tokens_saida is None:
        return "tokens não informados"
    partes = [
        f"{nome} não informada" if valor is None else f"{_plural(valor, 'token', 'tokens')} {de}"
        for nome, de, valor in (
            ("entrada", "de entrada", uso.tokens_entrada),
            ("saída", "de saída", uso.tokens_saida),
        )
    ]
    falta = f" ({_falta(uso.sem_tokens, uso.chamadas)})" if uso.sem_tokens else ""
    return ", ".join(partes) + falta


def _latencia(uso: UsoPapel) -> str:
    if uso.latencia_mediana_ms is None or uso.latencia_p95_ms is None:
        return "latência não informada"
    return f"latência: mediana {_duracao(uso.latencia_mediana_ms)}, p95 " + _duracao(
        uso.latencia_p95_ms
    )


def _falta(faltam: int, chamadas: int) -> str:
    return f"não informado em {_inteiro(faltam)} de {_plural(chamadas, 'chamada', 'chamadas')}"


def _conversas(quantidade: int) -> str:
    return _plural(quantidade, "conversa", "conversas")


def _plural(quantidade: int, singular: str, plural: str) -> str:
    return f"{_inteiro(quantidade)} {singular if quantidade == 1 else plural}"


def _brasileiro(numero: str) -> str:
    """Troca os separadores de 1,234.5 para 1.234,5, sem usar o idioma do sistema."""
    return numero.translate(str.maketrans(",.", ".,"))


def _inteiro(valor: int) -> str:
    return _brasileiro(f"{valor:,}")


def _dinheiro(valor: Decimal, moeda: str) -> str:
    texto = f"{valor:,.4f}"
    if valor and not Decimal(texto.replace(",", "")):
        # Arredondado, pareceria zero: mostra todas as casas.
        texto = f"{valor.normalize():f}"
    return f"{_uma_linha(moeda)} {_brasileiro(texto)}"


def _duracao(ms: float) -> str:
    if ms < 1:
        return "menos de 1 ms"
    if round(ms) < 1000:
        return f"{round(ms)} ms"
    return f"{_brasileiro(f'{ms / 1000:,.1f}')} s"


def _uma_linha(texto: str) -> str:
    """Dado do agente não pode criar linhas falsas no resumo."""
    return " ".join(texto.split())
