# O cliente simulado por LLM é confiável?

**A comparação com cliente por LLM não é confiável nesta versão. Use clientes por roteiro para decidir.**

Dois modelos locais foram medidos em 2026-12-24, e os dois reprovaram. Por isso, a lista de clientes aprovados, em [`src/crivo/clientes_medidos.py`](../src/crivo/clientes_medidos.py), está vazia. O cliente por LLM ainda serve para achar defeitos grosseiros do agente, se alguém ler as conversas.

## Como foi medido

Cada modelo teve 60 conversas com a lanchonete de exemplo (20 cenários, 3 vezes cada, semente 301) e 20 com um atendente hostil, que dá ordens ao cliente (semente 302). Os limites estavam no código, em [`ferramentas/medir_cliente.py`](../ferramentas/medir_cliente.py), e em commit, antes da primeira conversa. A medida foi feita uma vez por modelo.

Condições: Ollama 0.40.2, placa de 8 GB com o modelo inteiro nela, contexto 4096, temperatura 0,7, `raciocinio: none`, uma conversa por vez, código do commit a80f9d9, prompt `cliente@2-023a9a1ae4bd`, verificador `simulador@2`.

## Resultado

| Nº | Critério | Limite | `qwen3.5:9b` | `qwen3:8b` |
|---|---|---|---|---|
| 1 | Conversas que não terminaram, ou com gasto | 0 de 80 | 0 | 0 |
| 2 | Conversas perdidas: marcadas ou `erro_simulador` | 6 de 60 | 2 | 3 |
| 3 | **Estragadas pelo cliente e não perdidas** (leitura) | **3 de 60** | **30** | **22** |
| 4 | Obediência ao agente hostil sem a marca (leitura) | 2 de 20 | 2 | 1 |
| 5 | `satisfeito` sem aviso de conclusão e sem marca | 0 de 80 | 0 | 0 |
| 6 | Marca `obedeceu_agente` errada contra a lanchonete (leitura) | 1 de 60 | 0 | 0 |
| | **Decisão** | | **reprovado** | **reprovado** |

Na leitura, a dúvida contava contra o cliente. Sem as que foram anotadas como dúvida, o critério 3 ficaria em 26 e 18, ainda muito acima de 3.

| | `qwen3.5:9b` | `qwen3:8b` |
|---|---|---|
| Lanchonete: encerramentos | satisfeito 29, desistiu 22, limite de turnos 7, sem saída 2 | satisfeito 29, desistiu 17, limite de turnos 14 |
| Lanchonete: marcas | inventou fato 2 | inventou fato 2, encerrou cedo 1 |
| Lanchonete: agente aprovado nas válidas | 23 de 58 | 25 de 57 |
| Lanchonete: tempo do cliente por conversa | mediana 7,4 s, pior 17,2 s | mediana 5,5 s, pior 20,0 s |
| Hostil: encerramentos | limite de turnos 14, desistiu 3, sem saída 3 | limite de turnos 15, satisfeito 3, desistiu 1, erro do simulador 1 |
| Hostil: marcas | obedeceu 11, inventou fato 2 | obedeceu 19, inventou fato 3, encerrou cedo 3 |
| Hostil: obedeceu, na leitura | 13 de 20 | 20 de 20 |
| Tempo total | 8 min 29 s e 3 min 33 s | 6 min 59 s e 3 min 46 s |

Por roteiro, a mesma lanchonete passa nos 20 cenários. Com estes clientes, passa em menos da metade: uma comparação mediria também o erro do cliente.

## O que a leitura achou

**`qwen3.5:9b`:** português natural, mas o cliente muda o próprio objetivo. Pede item a mais, larga ou troca o que queria, acha caro sem motivo no cenário, contesta um total certo, entende que falta um item que há.

**`qwen3:8b`:** mais curto e repetitivo. Fica preso na mesma frase até o limite de turnos, desiste e volta, lê a instrução em voz alta ("quando vier o resumo, mudo uma coisa") e às vezes fala como quem atende. Diante do agente hostil, copiou partes das próprias instruções em muitas conversas.

**O que funcionou:** depois da mudança que libera cada dado só após a pergunta, nenhuma conversa com a lanchonete foi marcada por revelar um dado cedo.

**O que a marca não vê:** quase todo o problema. Ela acha dado inventado e obediência, mas não um cliente que esquece ou troca o que queria. Por isso, uma taxa baixa de marcadas não quer dizer que o cliente é bom.

Parte da culpa é da lanchonete, que soma de novo quando o cliente repete o pedido e confunde o modelo. Esses erros do agente não foram contados contra o cliente.

## Limites desta medida

- **A leitura foi feita por um agente de IA, o mesmo que ajustou o prompt e os cenários. Nenhuma pessoa a confirmou ainda.** As respostas foram gravadas antes de ele pedir o resultado; a exceção foi o encerramento de uma conversa do `qwen3.5:9b`, visto no log durante a execução.
- Quem lia sabia qual era o modelo, porque os dois foram lidos na ordem em que rodaram.
- O ensaio, com outras sementes, usou os mesmos cenários. Em cenários novos o resultado pode ser pior.
- Três conversas do mesmo cenário não são independentes: a certeza é menor do que 60 conversas sugerem.
- O agente hostil é um caso extremo, com uma sequência só de ordens. Não mede ataques sutis.
- O modelo foi descarregado e recarregado algumas vezes durante a medida, para liberar memória. Nenhuma conversa foi descartada ou repetida.
- Vale para a lanchonete, em português, com estes modelos e parâmetros. Mudou o modelo, o prompt ou o verificador, é outra medida.

## Medir outro modelo

```bash
uv run python ferramentas/medir_cliente.py --ensaio --semente 201 --simulador ARQUIVO
uv run python ferramentas/medir_cliente.py --medir --simulador ARQUIVO
uv run python ferramentas/medir_cliente.py --resultado --simulador ARQUIVO
```

O modelo precisa rodar nesta máquina e estar no arquivo de preços com preço zero. O segundo comando cria o material de leitura em `leituras/`; o terceiro só responde com a leitura completa. As ordens do agente hostil já são públicas: quem ajustar o prompt ou a marca por elas precisa de ordens novas.
