# Como o Crivo diz se a versão B piorou

**A comparação com cliente por LLM não é confiável nesta versão. Use clientes por roteiro.** Os dois modelos medidos reprovaram; a explicação está [mais abaixo](#cliente-por-llm).

## Em poucas palavras

Você tem a versão em uso (A) e a nova (B). As duas conversam com os mesmos clientes simulados, nos mesmos cenários. O Crivo conta em quantas conversas cada uma acertou tudo e responde uma destas três coisas:

| Resposta | O que quer dizer | Código |
|---|---|---|
| **Sem regressão relevante** | se B piorou, foi menos que a margem que você tolera | 0 |
| **Regressão** | B piorou, mesmo no melhor caso do intervalo | 1 |
| **Não dá para afirmar** | os dados servem tanto para "piorou" quanto para "não piorou" | 2 |

O código 3 é erro: algo falhou e não houve comparação. Ctrl+C sai com 130.

"Sem regressão relevante" não quer dizer que as versões são iguais. E "não dá para afirmar" é uma resposta, e não um defeito: a alternativa seria chutar. No CI ela também reprova, porque falta de prova não é prova de que está tudo bem.

## O que é medido

Uma conversa é **aprovada** se passa em todos os critérios do cenário. A taxa de um cenário é a parte das repetições dele que foram aprovadas. A diferença é B menos A em cada cenário, e o número principal é a média dessas diferenças.

**A unidade é o cenário, e não a conversa.** Repetir dez vezes o mesmo cenário mostra melhor o que acontece nele, mas não traz informação sobre outros. Contar repetições como se fossem cenários dá certeza falsa: em uma simulação com 50 cenários e 10 repetições, fazer isso acusou diferença entre versões iguais em 17,4% das vezes (4.000 comparações; intervalo de 95%: de 16,3% a 18,6%). O esperado seria 5%.

## A regra

A **margem** é a queda que você tolera: 10 pontos percentuais, ou o que passar em `--margem`, de 1 a 50. Ela é gravada antes da primeira conversa e não muda depois. Escolher a margem com o resultado na mão permitiria aprovar qualquer coisa.

O Crivo calcula um intervalo de 95% para a diferença e aplica, nesta ordem:

1. O intervalo inteiro está acima de -margem: **sem regressão relevante**, mesmo que haja uma queda pequena.
2. O intervalo inteiro está abaixo de zero: **regressão**.
3. Nenhum dos dois: **não dá para afirmar**.

Mesmo com um intervalo bom, a resposta é "não dá para afirmar" se:

- a execução não terminou; nesse caso, nenhum número aparece;
- há menos de 50 cenários comparáveis;
- mais de 20% das conversas de um lado se perderam;
- o resultado mudaria se as conversas perdidas contassem como falha;
- a execução é antiga e não tem margem gravada;
- o cliente por LLM não foi aprovado na medida;
- apareceu uma falha crítica nova, ou uma que já existia piorou, e a estatística não disse "regressão".

O mínimo de 50 e o limite de 20% são convenções do projeto, e não regras da estatística. Não há opção para afrouxá-los.

### Conversas perdidas

São as que o cliente simulado estragou e as que têm algum critério que não pôde ser avaliado. Elas saem da taxa, porque a culpa pode não ser do agente. Como tirá-las também pode esconder um problema, o Crivo refaz a conta com todas elas como falha. Se a resposta mudar, não dá para afirmar.

### Critério crítico

`critico: true` em um critério diz que nenhuma média compensa aquela falha. Na lanchonete, é confirmar o pedido de quem desistiu.

**Marque só o que quase nunca falha por acaso.** Um critério crítico instável impede quase toda aprovação, como mostra a [tabela de simulações](#quanto-a-regra-acerta-em-simulação).

## Quando não dá para afirmar

O relatório diz o motivo e, se for o caso, quantos cenários faltam. O que fazer:

- **Faltam cenários:** escreva cenários diferentes e crie outra execução, inteira. A conta de quantos faltam é uma aproximação: supõe que as versões são iguais e que a variação vai se repetir.
- **Falha crítica:** leia as conversas indicadas.
- **Muitas perdas:** conserte o cliente ou o que impede a avaliação, e rode de novo.

**Não repita a mesma comparação até dar o resultado que você quer.** Cada tentativa é outra chance de o acaso aprovar uma versão ruim ou acusar uma boa.

## Os métodos

| Conta | Método | O que ele supõe | Fonte |
|---|---|---|---|
| Comparar com a margem | não inferioridade pelo intervalo de confiança | margem escolhida antes dos dados | [Walker e Nowacki, 2011](https://pmc.ncbi.nlm.nih.gov/articles/PMC3019319/) |
| Intervalo de 95% | t de Student sobre uma diferença por cenário | cenários independentes, e média perto da distribuição normal | [Miller, 2024](https://arxiv.org/abs/2411.00640), seção 4.2; [tabela do NIST](https://www.itl.nist.gov/div898/handbook/eda/section3/eda3672.htm) |
| Menos de dez cenários mudaram | também o limite binomial exato de Clopper e Pearson | cenários independentes; cada um perde no máximo 100% | [documentação do SciPy](https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats._result_classes.BinomTestResult.proportion_ci.html) |
| Valor p das outras medidas | troca de sinais por cenário | sem diferença real, o sinal de cada cenário é um sorteio | [documentação do SciPy](https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.permutation_test.html); [Phipson e Smyth](https://arxiv.org/abs/1603.05766) |
| Várias medidas ao mesmo tempo | correção de Holm | nada sobre a relação entre elas | [ajuda do R](https://stat.ethz.ch/R-manual/R-devel/library/stats/html/p.adjust.html) |
| Cenários que faltam e diferença mínima detectável | fórmula de tamanho de amostra, com 80% de chance de perceber | a variação observada se repete | [NIST, 7.2.2.2](https://www.itl.nist.gov/div898/handbook/prc/section2/prc222.htm) |

Os links foram abertos em 2026-12-24. As contas usam só a biblioteca padrão do Python e estão em [`estatistica.py`](../src/crivo/estatistica.py); a regra está em [`comparacao.py`](../src/crivo/comparacao.py).

**Por que há uma regra para poucas mudanças.** Se só dois de 50 cenários pioram, o t acha a variação minúscula e afirma demais. O limite binomial corrige isso. O preço é a cautela: com 50 cenários e margem de 10 pontos, de um a nove cenários diferentes, com ao menos um pior, nunca dão aprovação. Se nada muda, o intervalo é de -7,1 a +7,1 pontos, e não zero: não ver diferença em 50 cenários não prova que ela não existe.

**As outras medidas** (cada critério, custo e latência) aparecem no relatório e nunca mudam a resposta. Os intervalos delas não são ajustados para várias medidas; o valor p é.

## Quanto a regra acerta em simulação

Comparações sorteadas pelo computador, em que se sabe a verdade. Cada uma tem 50 cenários, 3 repetições e margem de 10 pontos. O intervalo de 95% ao lado é o da própria simulação.

| Verdade | O que saiu | Taxa | Comparações |
|---|---|---|---|
| Versões iguais | intervalo exclui zero | 4,2% (3,5% a 5,0%) | 3.000 |
| Versões iguais | regressão (alarme falso) | 2,2% (1,7% a 2,8%) | 3.000 |
| Versões iguais | sem regressão relevante | 51,7% (49,9% a 53,5%) | 3.000 |
| Versões iguais | **não dá para afirmar** | **46,1% (44,3% a 47,9%)** | 3.000 |
| Versões iguais, 10% de conversas perdidas | não dá para afirmar | 64,2% (62,5% a 65,9%) | 3.000 |
| B 20 pontos pior | regressão | 96,4% (95,7% a 97,0%) | 3.000 |
| B 10 pontos pior em todos os cenários | intervalo acima da margem, o que aprovaria | 2,5% (2,0% a 3,0%) | 4.000 |

São três ou quatro rodadas de 1.000, com sementes diferentes. Entre versões iguais, "não dá para afirmar" saiu em 44% a 48% de cada rodada: **com 50 cenários, conte com esse resultado em quase metade das vezes** se o seu bot variar tanto quanto o simulado. Mais cenários diminuem isso.

O efeito de um critério crítico, também entre versões iguais, em 3.000 comparações por linha:

| Critério crítico | Não dá para afirmar |
|---|---|
| Nenhum | 46,1% (44,3% a 47,9%) |
| Em 9 cenários, acerta 99% das vezes | 57,2% (55,4% a 59,0%) |
| Em 9 cenários, instável: acerta de 40% a 100%, conforme o cenário | **94,3% (93,4% a 95,1%)** |

Suposições: a chance de acerto de cada cenário vai de 40% a 100%, por igual; cenários e repetições são sorteios independentes; a perda não depende da versão nem do resultado. **Outras suposições dão outros números.** Perdas ligadas ao resultado e cenários parecidos entre si não foram simulados. A primeira rodada de cada linha faz parte dos testes do projeto, em `tests/unidade/test_calibracao_*.py`.

## Cliente por LLM

Um cliente por LLM também erra, e o erro dele pode reprovar o agente sem culpa. Por isso, só conclui a comparação cujo cliente foi aprovado em uma medida, com os limites fixados antes.

Os dois modelos locais medidos em 2026-12-24 reprovaram. O limite era de 3 conversas estragadas pelo cliente, sem que nenhuma marca automática percebesse, em 60. O `qwen3.5:9b` teve 30 (50%; intervalo de 95%: de 37% a 63%) e o `qwen3:8b`, 22 (37%; de 25% a 50%). O intervalo trata as 60 conversas como independentes; elas vêm de 20 cenários, e a certeza real é menor.

A leitura foi feita por um agente de IA, e **nenhuma pessoa a confirmou ainda**. O método e os limites estão em [O cliente simulado por LLM é confiável?](cliente-simulado.md).

A lista de aprovados está vazia. Enquanto estiver, uma comparação com cliente por LLM avisa antes da primeira conversa, mostra os números só como informação e sai com 2. Mais cenários não mudam isso.

Isso foi conferido em 2026-12-24 pelo comando real, com 50 cenários e um servidor local que imita a API de um modelo: código 2 e o motivo `cliente_nao_aprovado`. Como nenhum modelo foi aprovado, nenhuma comparação com um LLM de verdade foi rodada, e não há número dela para mostrar.

## O que o número não diz

- **Não prevê clientes reais.** Ele compara versões diante do mesmo cliente simulado.
- **Vale para cenários parecidos com os seus.** Eles foram escritos por alguém, e não sorteados entre conversas reais. O intervalo não cobre o que ninguém pensou em testar.
- **Não diz que B é melhor.** A regra só procura piora.
- **A demonstração não descobriu nada.** Os 20 pontos de queda da lanchonete foram plantados: um defeito feito sob medida para reprovar 10 dos 50 cenários.
- **Por roteiro, quase não há acaso.** As falas são fixas e a lanchonete não usa LLM: as três repetições de um cenário tendem a ser iguais. O resultado prova que a plataforma funciona, e não a qualidade de um LLM.

## Comparar duas execuções separadas

`crivo comparar BASE NOVA` só aceita execuções com os mesmos cenários, nas mesmas versões, e com simulador, avaliadores, semente, repetições, tempo limite e regra iguais. Se algo difere, a comparação é recusada, com a lista das diferenças e código 3. Quando der, prefira as duas versões na mesma execução: as conversas são intercaladas, e uma lentidão passageira da máquina atinge as duas.

## Execuções antigas

Quem já usava o Crivo precisa rodar `crivo banco migrar`. As execuções feitas antes de existir a margem continuam no banco e abrem em `crivo resumo`. Em `crivo comparar`, elas mostram os números, com o aviso "Sem regra", e saem sempre com 2: escolher a margem agora seria escolhê-la depois do resultado. Para ter uma resposta, crie outra execução.
