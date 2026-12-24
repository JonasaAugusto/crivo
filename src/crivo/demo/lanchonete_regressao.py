"""A mesma lanchonete com um defeito plantado: esquece de perguntar o troco.

Quem paga em dinheiro vai direto para o resumo, como se o troco já estivesse resolvido. O
tamanho é conhecido porque foi escolhido: por roteiro, reprova 10 dos 50 cenários de
`cenarios/lanchonete`, uma queda de 20 pontos percentuais. Serve para conferir a comparação, e
não é um defeito que o Crivo tenha descoberto. Com cliente por LLM a queda pode ser outra.
"""

from crivo.contratos import ContextoAgente, RespostaAgente
from crivo.demo.lanchonete import _atender, _Atendimento


class _SemPerguntarTroco(_Atendimento):
    def definir_pagamento(self, forma: str, troco: int | None = None, *, resolvido: bool) -> None:
        super().definir_pagamento(forma, troco, resolvido=resolvido or forma == "dinheiro")


def responder(mensagem: str, contexto: ContextoAgente) -> RespostaAgente:
    atendimento = _SemPerguntarTroco(contexto.estado)
    texto = _atender(atendimento, mensagem)
    return RespostaAgente(texto, tuple(atendimento.chamadas))
