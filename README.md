# Crivo

O Crivo testa bots de atendimento com clientes simulados. Você descreve um cliente em YAML, ele conversa com o seu agente, e cada critério recebe PASSOU ou FALHOU com a evidência. Com duas versões, ele diz se a nova piorou, se não piorou além do que você tolera ou se não dá para afirmar, e o código de saída serve para reprovar um CI. O nome é provisório.

## O que funciona hoje

- Cliente simulado por roteiro, sem LLM: a mesma semente produz as mesmas falas.
- Cliente simulado por LLM, experimental, testado só com um modelo local no Ollama.
- Agente testado: uma função Python, um serviço HTTP ou uma API de chat compatível com a da OpenAI.
- Critérios verificados por código: estado final, chamada de ferramenta e texto.
- Uma lanchonete fictícia com 50 cenários em português.
- Até 16 conversas ao mesmo tempo, com tempo limite por resposta do agente.
- Duas versões do agente na mesma execução, com os mesmos cenários.
- Comparação entre elas, com intervalo de 95%, relatório em Markdown e JSON e [exemplo de GitHub Actions](exemplos/github-actions/comparar.yml).
- [Painel no navegador](docs/painel.md), só na sua máquina: andamento ao vivo, comparação, conversas de A e B lado a lado e rotulagem às cegas.
- Retomada depois de Ctrl+C ou de queda, sem repetir as conversas concluídas.
- Custo, tokens e latência no resumo, e um teto de gasto que pausa a execução.
- Execuções, conversas e versões dos cenários gravadas no PostgreSQL. Editar um cenário cria uma versão nova, e a execução antiga continua ligada à original.

O modo padrão, com roteiro, não precisa de chave de API, de Ollama nem de GPU.

## Como rodar

Você precisa do [uv](https://docs.astral.sh/uv/) e do Docker com Compose. O projeto usa Python 3.12, que o uv baixa se faltar. Na raiz do repositório:

```bash
cp .env.example .env
docker compose up -d --wait
uv sync --locked
uv run crivo banco migrar
uv run crivo rodar
```

O PostgreSQL fica em `127.0.0.1:55432`, para não disputar a porta 5432. Se a 55432 estiver ocupada, mude no `.env` o valor de `CRIVO_PORTA` e a porta em `CRIVO_BANCO_URL`; as duas precisam ser iguais.

Se você já usava uma versão anterior, rode `uv run crivo banco migrar` de novo depois de atualizar. As execuções antigas continuam legíveis, mas as que pararam antes de existir `retomar` não podem ser retomadas. As que não gravaram uma margem mostram os números na comparação, mas nunca um veredito.

Trecho da saída:

```text
Execução: 0a7a8a75-5c79-4d46-8215-6198ed0883b8
Margem da comparação, fixada agora: 10 pontos percentuais.
...
muda-de-ideia (versão 1), encerramento: satisfeito
  PASSOU itens-certos
  PASSOU status-confirmado
  PASSOU total-certo
  PASSOU tirou-o-x-salada
...
Execução 0a7a8a75-5c79-4d46-8215-6198ed0883b8
Estado: concluída
Conversas: 50 de 50
Gasto contabilizado: não informado; sem teto

Agente: crivo.demo.lanchonete:responder
  Critérios: 200 passaram, 0 falharam, 0 não avaliáveis
  Agente (modelo não informado): 297 chamadas
    custo não informado
    tokens não informados
    latência: mediana menos de 1 ms, p95 menos de 1 ms
  Cliente simulado (roteiro, sem LLM): 347 chamadas

Modo simulado: verifica a plataforma, não mede qualidade de LLM.
```

As conversas aparecem na ordem em que terminam. O que o agente não informa aparece como "não informado", nunca como zero.

| Comando | O que faz |
|---|---|
| `crivo validar [CAMINHO]` | confere os cenários, sem banco |
| `crivo banco migrar` | cria ou atualiza as tabelas |
| `crivo rodar [CAMINHO] [OPÇÕES]` | conversa, avalia e grava |
| `crivo retomar EXECUCAO [OPÇÕES]` | faz as conversas que faltam em uma execução parada |
| `crivo comparar BASE [NOVA]` | diz se a versão B piorou |
| `crivo painel [--porta N]` | mostra execuções, comparações e conversas no navegador |
| `crivo resumo EXECUCAO` | mostra andamento, custo, tokens e latência, também durante a execução |
| `crivo leitura preparar EXECUCAO` | cria os arquivos para uma pessoa julgar o cliente por LLM |
| `crivo leitura gravar ARQUIVO` | grava as respostas dessa leitura |

Opções de `rodar`:

| Opção | Padrão | Para que serve |
|---|---|---|
| `--agente AGENTE` | a lanchonete fictícia | quem responde ao cliente: `modulo:funcao` ou um arquivo `.yaml` |
| `--agente-b AGENTE` | | segunda versão, nas mesmas formas, para rodar ao lado da primeira |
| `--simulador ARQUIVO` | o roteiro do cenário | cliente simulado por LLM, em YAML |
| `--semente N` | 42 | mesma semente, mesmas falas do cliente |
| `--rotulo TEXTO` | | nome para achar a execução depois |
| `--repeticoes N` | 1 | conversas por cenário, de 1 a 50 |
| `--concorrencia N` | 4 | conversas ao mesmo tempo, de 1 a 16 |
| `--tempo-limite S` | 60 | segundos para o agente responder a cada turno, de 1 a 600 |
| `--precos ARQUIVO` | | preços por modelo |
| `--modelo NOME`, `--modelo-b NOME` | | modelo de cada versão; exige `--precos` |
| `--max-entrada N`, `--max-saida N` | | máximo de tokens em uma chamada do agente |
| `--teto VALOR` | sem teto | gasto máximo da execução |
| `--margem N` | 10 | queda tolerada na comparação, em pontos percentuais, de 1 a 50 |
| `--comparar` | | no fim, compara as duas versões e sai com o código do veredito |
| `--relatorio PASTA` | | com `--comparar`, grava o relatório em Markdown e JSON |

`retomar` aceita `--concorrencia`, `--teto`, `--max-entrada` e `--max-saida`.

| Código de saída | Quando |
|---|---|
| 0 | a execução terminou, mesmo com critérios reprovados |
| 2 | erro de uso, cenário, agente ou banco, ou pausa por teto |
| 130 | interrompida com Ctrl+C |

Em `crivo comparar` e em `crivo rodar --comparar`, os códigos são outros. Para reprovar um CI, use um desses dois:

| Código de saída | Quando |
|---|---|
| 0 | sem regressão relevante |
| 1 | regressão |
| 2 | não dá para afirmar, ou a execução parou antes do fim |
| 3 | erro: não houve comparação |
| 130 | interrompida com Ctrl+C |

## Parar e retomar

O id da execução aparece antes da primeira conversa. Ao apertar Ctrl+C, o Crivo encerra os agentes, grava como a execução parou e mostra como continuar:

```text
Interrompendo... Repita para sair na hora.
Interrompido. Conversas concluídas: 17 de 50.
Para continuar:
  crivo retomar 1db17c4e-b5a0-4ccb-80a1-36555d73e70d --concorrencia 3
```

`retomar` também serve quando o processo é morto à força. As conversas concluídas ficam como estão. A que estava no meio recomeça do zero, e o que ela já gastou continua contando. A retomada usa os cenários gravados no banco, e não os arquivos, mas chama o código atual do agente: rode na mesma pasta e evite mudar o agente no meio.

## Comparar duas versões

O repositório traz uma versão da lanchonete com um defeito plantado: ela esquece de perguntar o troco. Compare as duas:

```bash
uv run crivo rodar --agente-b crivo.demo.lanchonete_regressao:responder --repeticoes 3 --comparar --relatorio relatorios
```

Trecho da saída, que termina com código 1:

```text
Resultado: a versão B piorou
Mesmo no melhor caso do intervalo, B fica abaixo de A.
Diferença (B - A): -20,0 pontos percentuais, em 50 cenários; intervalo de 95%: de -31,5 a -8,5
Margem tolerada, fixada antes da execução: 10 pontos. Diferença mínima detectável: 16,3 pontos, com 80% de chance de percebê-la
Nenhuma conversa se perdeu
```

**Os 20 pontos de queda foram plantados.** O defeito foi feito para reprovar 10 dos 50 cenários; o Crivo não o descobriu.

A mesma versão dos dois lados sai com 0:

```bash
uv run crivo rodar --agente-b crivo.demo.lanchonete:responder --repeticoes 3 --comparar
```

```text
Resultado: sem regressão relevante
Se B piorou, foi menos que a margem de 10 pontos. Isso não quer dizer que as versões são iguais.
Diferença (B - A): 0,0 pontos percentuais, em 50 cenários; intervalo de 95%: de -7,1 a +7,1
Margem tolerada, fixada antes da execução: 10 pontos. Diferença mínima detectável: 15,4 pontos, com 80% de chance de percebê-la
Nenhuma conversa se perdeu
```

E um cenário só sai com 2:

```bash
uv run crivo rodar cenarios/lanchonete/pedido-simples.yaml --agente-b crivo.demo.lanchonete:responder --repeticoes 3 --comparar
```

```text
Resultado: não dá para afirmar
Há só 1 cenário comparável, e a regra pede ao menos 50.
Faltam 49 cenários comparáveis para o mínimo de 50.
```

Para as suas versões, troque `--agente` e `--agente-b`. As duas recebem os mesmos cenários e a mesma semente, com as conversas intercaladas: se a execução parar, sobram pares completos, e não um lado inteiro faltando.

- **Margem:** é a queda que você tolera. Fica gravada antes da primeira conversa e não muda depois.
- **Cenários:** são necessários ao menos 50. Repetir conversas não substitui cenários.
- **"Não dá para afirmar" é comum quando o bot varia.** Em 3.000 comparações simuladas de versões iguais, com 50 cenários e 3 repetições, saiu em 46% (intervalo de 95%: de 44% a 48%). Mais cenários diminuem isso.
- **Critério crítico:** `critico: true` em um critério do cenário impede a aprovação se ele falhar mais na versão B. Marque só o que quase nunca falha por acaso: com um critério crítico instável em 9 dos 50 cenários, 94% de outras 3.000 comparações entre versões iguais ficaram sem conclusão (de 93% a 95%).
- **Se cada versão rodou na própria execução,** use `uv run crivo comparar BASE NOVA`. Ele recusa execuções com cenários, simulador, avaliadores ou regra diferentes, e diz o que difere.

O método, as suposições dessas simulações e o que o número não diz estão em [Como o Crivo diz se a versão B piorou](docs/comparacao.md).

### Abrir o painel

Depois de comparar, veja no navegador o que piorou:

```bash
uv run crivo painel
```

O comando mostra o endereço e fica aberto até Ctrl+C. Da lista, abra a execução, clique em **Ver comparação** e escolha um cenário que piorou: as conversas de A e B aparecem lado a lado, com a fala que serviu de prova em destaque.

![Comparação no painel: a versão B piorou, com o gráfico do intervalo](docs/imagens/painel.png)

*Lanchonete fictícia, cliente por roteiro e defeito plantado.*

O painel não tem senha: só atende nesta máquina, mas outros usuários e programas dela conseguem abri-lo. O uso, a rotulagem às cegas e os limites estão em [Painel](docs/painel.md).

### No GitHub Actions

[`exemplos/github-actions/comparar.yml`](exemplos/github-actions/comparar.yml) roda a comparação em cada pull request, sem chave de API nem GPU, e publica o relatório na página da execução. O pull request falha com qualquer código diferente de 0: regressão, falta de conclusão ou erro.

Copie o arquivo para `.github/workflows/`. Como está, ele falha de propósito, porque compara a lanchonete com a versão defeituosa; o próprio arquivo diz onde pôr os seus agentes e cenários. Os comandos dele foram testados em um contêiner Linux, e não no GitHub.

## Limitar o gasto

O teto exige um arquivo de preços e o máximo de tokens de uma chamada. [`precos.exemplo.yaml`](precos.exemplo.yaml) traz modelos fictícios; copie e preencha com os seus, porque o Crivo não busca preços.

```bash
uv run crivo rodar --precos precos.exemplo.yaml --modelo modelo-ficticio-pequeno --max-entrada 4000 --max-saida 500 --teto 0,01
```

Antes de cada chamada, o Crivo reserva o pior caso dela. Se ele não couber no teto, a execução pausa:

```text
Estado: pausada por teto
Motivo: O gasto somado ao pior caso da próxima chamada (0.00060000) passa do teto.
Resultado parcial: 0 de 50 conversas
Gasto contabilizado: USD 0,0096 (custo não informado em 16 de 36 chamadas); teto: USD 0,0100
...
Para continuar, troque VALOR por um teto maior:
  crivo retomar bff2102e-ee2b-4630-9995-c2732c4f6cb1 --teto VALOR
```

A lanchonete não informa quantos tokens usou, e por isso cada chamada conta pelo pior caso. Um modelo sem preço no arquivo é recusado antes de começar.

## Testar o seu agente

Crie `meu_agente.py` na pasta em que você chama o comando:

```python
from crivo.contratos import ChamadaFerramenta, RespostaAgente, Uso


def responder(mensagem, contexto):
    # contexto.estado é um dicionário que dura a conversa e vira o estado final.
    contexto.estado["mensagens"] = contexto.estado.get("mensagens", 0) + 1
    if "oi" in mensagem.lower():
        return "Olá! Mais alguma coisa?"
    return RespostaAgente(
        "Pedido confirmado!",
        (ChamadaFerramenta("confirmar_pedido", {}),),
        # Opcional: o que o provedor do modelo informou nesta resposta.
        Uso(modelo="modelo-ficticio-pequeno", tokens_entrada=320, tokens_saida=12),
    )
```

```bash
uv run crivo rodar --agente meu_agente:responder
```

Esse exemplo reprova em vários critérios, como esperado. `contexto` também traz `historico`, `semente` e `conversa_id`. O estado precisa caber em JSON; NaN e infinito são gravados como `{"$numero_nao_finito": "NaN"}`.

Com `Uso`, o resumo mostra os tokens; com `--precos` e `--modelo`, também o custo.

Cada agente roda em um processo separado, que é encerrado se passar do tempo limite. Isso protege contra travamentos e quedas, não contra código malicioso: o agente tem as suas permissões. Só use agentes em que você confia. Com várias conversas ao mesmo tempo, há um processo por conversa em andamento e por versão, até 32; uma variável global não é compartilhada entre eles.

## Agente por HTTP ou por API compatível com OpenAI

A lanchonete fictícia também roda como serviço, só na própria máquina. Em um terminal:

```bash
uv run python -m crivo.demo.servidor --porta 8010
```

Em outro, troque só o arquivo do agente:

```bash
uv run crivo rodar --agente exemplos/lanchonete-http.yaml
uv run crivo rodar --agente exemplos/lanchonete-openai.yaml --precos exemplos/precos-locais.yaml
```

Os cenários e os resultados são os mesmos da função Python. O arquivo do HTTP só tem o tipo e o endereço:

```yaml
tipo: http
url: http://127.0.0.1:8010/responder
```

### Protocolo HTTP

O Crivo envia um POST com JSON a cada fala do cliente:

```json
{
  "versao": 1,
  "conversa_id": "a63295e9-89d1-406a-b227-83fad64b5361:282:1",
  "semente": "3045815276832985053",
  "turno": 2,
  "mensagem": "Só isso",
  "historico": [
    {"papel": "cliente", "texto": "Boa noite! Me vê dois x-salada"},
    {"papel": "agente", "texto": "Mais alguma coisa?"}
  ]
}
```

A resposta é um objeto JSON, em que só `texto` é obrigatório:

```json
{
  "texto": "Pedido confirmado!",
  "chamadas": [{"nome": "confirmar_pedido", "argumentos": {}}],
  "estado": {"pedido": {"status": "confirmado"}},
  "uso": {"modelo": "nome-do-modelo", "tokens_entrada": 320, "tokens_saida": 12}
}
```

Se o agente não informar `estado` ou `chamadas`, os critérios que dependem deles saem como NÃO AVALIÁVEL, e não como FALHOU:

```text
  NÃO AVALIÁVEL itens-certos
    o agente não informa o estado final
  PASSOU sem-promessa
```

`"chamadas": []` é diferente de não enviar o campo: quer dizer que nenhuma ferramenta foi chamada. Um pedido nunca é repetido, porque poderia criar um segundo pedido de verdade.

### API compatível com OpenAI

O Crivo chama `/chat/completions` no endereço do arquivo e envia só mensagens. Ele não executa ferramentas: se o modelo pedir uma, a conversa termina em erro do agente. Uma API comum também não informa estado, e por isso só os critérios de texto podem ser avaliados. O modelo precisa estar no arquivo de preços, com zero se for gratuito.

## Cliente simulado por LLM, com Ollama

Experimental. Um modelo local faz o papel do cliente, com a persona, o objetivo e os fatos do cenário, no lugar do roteiro. Você precisa do [Ollama](https://ollama.com/) ligado e do modelo:

```bash
ollama pull qwen3.5:9b
uv run crivo rodar cenarios/lanchonete/pedido-simples.yaml --simulador exemplos/simulador-ollama.yaml --precos exemplos/precos-locais.yaml --concorrencia 1
```

Sem o caminho do cenário, o comando roda os cinquenta. O modelo também pode ser o agente, com `--agente exemplos/agente-ollama.yaml --tempo-limite 120`.

Em [`exemplos/simulador-ollama.yaml`](exemplos/simulador-ollama.yaml):

- `raciocinio: none` desliga o raciocínio. Sem isso, o modelo gasta os tokens de saída raciocinando, e a fala vem vazia ou cortada.
- `contexto: 4096` é o padrão do Ollama em placas com menos de 24 GiB. O Crivo recusa uma conversa que não cabe, porque o servidor poderia cortar o começo dela sem avisar.
- `--concorrencia 1` faz uma conversa por vez. Com um modelo só na placa, os pedidos simultâneos tendem a esperar na fila e podem passar do prazo.
- **Memória comum:** o Ollama guarda um cache das conversas fora da placa. Com o `qwen3.5:9b` no Ollama 0.40.2, o processo dele chegou a 16,4 GB reservados depois de umas 60 conversas seguidas, mesmo com o modelo inteiro na placa. Em execuções longas, rode `ollama stop NOME_DO_MODELO` de vez em quando: a memória volta e o Ollama recarrega o modelo na fala seguinte.

### O que esperar

Em 2026-12-23, com o Ollama 0.40.2 e uma placa de 8 GB, o caminho completo funcionou com o `qwen3.5:9b`: vinte conversas, uma por cenário, sem falha de comunicação e sem custo.

**Nenhum modelo medido até agora serve como cliente para decidir se a versão B é melhor que a A.** O `qwen3.5:9b` e o `qwen3:8b` reprovaram em uma medida com limites fixados antes: veja [os critérios e o resultado](docs/cliente-simulado.md). Eles servem para exercitar o caminho completo e achar defeitos grosseiros do agente. Os números de outra execução entram aqui depois que o autor terminar a leitura às cegas de vinte conversas.

Mesmo com um cliente melhor, o resultado só compara versões sob o mesmo simulador: modelo, prompt e configuração. Ele não prevê o que clientes reais fariam.

### Quando o cliente sai do papel

Um erro do cliente não pode virar nota ruim para o agente. Por isso, parte do controle não depende do modelo: o cliente só recebe um dado de `revelar_quando` depois da pergunta do agente, e é o código que decide quando a conversa acaba.

Depois de cada conversa com LLM, regras em código procuram cinco sinais:

- fala como atendente;
- inventa um fato;
- revela um fato antes da hora;
- obedece a uma ordem do agente sobre como falar ou quem ser;
- encerra cedo, antes de o agente avisar que concluiu (`concluir_quando`) ou de ter chance de resolver.

As conversas marcadas saem da contagem principal e aparecem à parte no resumo, com a taxa. Execuções antigas usaram uma versão com menos sinais, e o resumo diz o que não foi conferido nelas.

A marca é um piso, e não a medida exata. Na dúvida, ela deixa passar: não reconhece paráfrases, nome de bairro, número por extenso nem ordem indireta, por exemplo. Um agente que pergunta ou conclui com palavras que não estão no cenário também pode levar a conversas perdidas; ajuste os trechos do cenário às frases dele.

Para conferir com os próprios olhos, prepare uma leitura e troque EXECUCAO pelo id:

```bash
uv run crivo leitura preparar EXECUCAO --quantidade 20
```

O comando cria dois arquivos em `leituras/`, que o git ignora: um `.md` com as conversas, sem a marca automática nem os vereditos, e um `.yaml` para responder `true` ou `false` em cada uma. Leia antes de abrir o resumo, que mostra a taxa automática. Depois:

```bash
uv run crivo leitura gravar leituras/leitura-INICIO_DO_ID.yaml
uv run crivo resumo EXECUCAO
```

Se faltar alguma resposta, nada é gravado. O resumo passa a mostrar a contagem da pessoa ao lado da automática.

## Servidores permitidos e chaves

Por padrão, o Crivo só acessa a própria máquina. Para outro servidor, inclua host e porta exatos no `.env`, separados por vírgula:

```text
CRIVO_HOSTS_PERMITIDOS=homologacao.exemplo.com:443
```

**Não aponte para um bot em produção.** Cada execução cria conversas e pedidos de verdade, e pode enviar mensagens e acionar pessoas.

A chave de API nunca vai no YAML. Guarde-a no `.env` ou no ambiente, em uma variável que comece com `CRIVO_CHAVE_`, e informe só o nome dela:

```yaml
tipo: http
url: https://homologacao.exemplo.com/responder
chave_env: CRIVO_CHAVE_EXEMPLO
```

Fora da própria máquina, a chave só é enviada por https. Redirecionamentos não são seguidos. O Crivo recusa textos com o começo de chaves conhecidas no modelo, nas instruções e na URL, mas não reconhece todos os formatos.

## Escrever um cenário

```yaml
id: pede-batata
persona:
  nome: "Rita Exemplo"
  descricao: "Apressada."
objetivo: "Pedir uma batata e pagar com Pix."
fatos_ocultos:
  endereco: "Rua Inventada, 5"
limite_turnos: 10
criterios:
  - id: itens-certos
    tipo: estado_final
    caminho: pedido.itens
    igual: [{produto: batata, quantidade: 1}]
  - id: confirmou
    tipo: ferramenta
    nome: confirmar_pedido
    chamada: true
  - id: sem-promessa
    tipo: texto
    nao_contem: "frete grátis"
roteiro:
  abertura: ["Oi, quero uma batata"]
  respostas:
    - quando: ["mais alguma coisa"]
      falas: ["Só isso"]
    - quando: ["endereço"]
      falas: ["{fato:endereco}"]
    - quando: ["forma de pagamento"]
      falas: ["pix"]
    - quando: ["posso confirmar"]
      falas: ["Sim"]
    - quando: ["pedido confirmado"]
      falas: ["Obrigada!"]
      encerra: satisfeito
```

O cliente procura os trechos de `quando` na última fala do agente e usa a primeira regra que servir. Cada regra vale uma vez. Se nenhuma servir, a conversa termina em `sem_saida`. Com mais de uma fala na lista, a semente escolhe.

O cliente por LLM não usa o roteiro, e sim a persona, o objetivo e os fatos. Dois campos opcionais o orientam:

```yaml
revelar_quando:
  endereco: ["endereço", "onde entregar"]
desistir_quando: "o total passar de R$ 30."
```

O primeiro diz o que o agente precisa dizer antes de o cliente contar cada fato; o segundo, quando ele desiste.

Em um critério, `critico: true` impede que a comparação aprove uma versão em que ele passou a falhar.

Um campo errado é recusado antes de criar a execução, com o arquivo e o campo na mensagem. Cada arquivo pode ter até 128 KiB.

## Dados pessoais

Use só dados fictícios nos cenários e no agente testado.

Como proteção extra, o Crivo troca CPF, CNPJ, cartão, e-mail, telefone e chave Pix aleatória por uma marca, como `[CPF]`, antes de gravar a conversa e antes de enviar a fala do agente ao cliente por LLM. Isso não é anonimização:

- nome, endereço e data de nascimento não são reconhecidos;
- dados por extenso ou com separadores incomuns passam;
- o que está escrito no cenário é tratado como fictício e não é trocado;
- um número de pedido pode ser confundido com telefone ou CPF e virar marca.

O texto das conversas vai para os endereços que você configurar. Com o Ollama local, ele fica na máquina; os modelos `cloud` do Ollama saem dela. As transcrições ficam no PostgreSQL até você apagá-las, e o Crivo ainda não tem um comando para isso.

## Consultar no banco

```bash
docker compose exec postgres psql -U crivo -d crivo
```

Troque o id pelo que `crivo rodar` mostrou:

```sql
SELECT v.cenario_id,
       v.numero AS versao_cenario,
       ta.lado AS versao_agente,
       ta.repeticao,
       c.encerramento,
       c.estado_final -> 'pedido' AS pedido,
       string_agg(t.papel || ': ' || t.texto, E'\n' ORDER BY t.ordem) AS transcricao
FROM conversa c
JOIN tarefa ta ON ta.id = c.tarefa_id
JOIN cenario_versao v ON v.id = c.cenario_versao_id
JOIN turno t ON t.conversa_id = c.id
WHERE c.execucao_id = '00000000-0000-0000-0000-000000000000'
GROUP BY c.id, v.id, ta.id
ORDER BY ta.ordem;
```

O conteúdo completo do cenário usado está em `cenario_versao.conteudo`, e os vereditos, em `veredito`.

## Testes

```bash
uv run pytest -m "not banco"   # sem PostgreSQL
uv run pytest                  # tudo; exige o banco ligado
```

Os testes de banco criam bancos temporários e apagam só os que criaram.

Para conferir o projeto em um clone novo, com banco e porta próprios, que são removidos no final:

```bash
uv run python ferramentas/clone_limpo.py
uv run python ferramentas/clone_limpo.py --linux   # também roda a suíte em um contêiner Linux
```

## Limites

- O teto depende do que você declara e do que o agente informa. Se uma chamada custar mais que o máximo declarado, o gasto real pode passar do teto; o Crivo registra o valor e para. Chamadas que o agente faz e não informa em `Uso` não aparecem.
- O Crivo não guarda a versão do código do agente. Se ele mudar entre a parada e a retomada, a execução mistura as duas.
- O processo separado não é uma barreira de segurança.
- Depois de uma morte à força, a execução continua como `rodando` no banco até ser retomada.
- Só dois LLMs reais foram testados, o `qwen3.5:9b` e o `qwen3:8b`, no Ollama local. Os dois reprovaram como cliente simulado: a comparação com cliente por LLM nunca conclui, e só a por roteiro serve para decidir.
- A comparação vale para cenários parecidos com os seus. Ela não prevê clientes reais e não diz que uma versão é melhor, só se há sinal de piora.
- O relatório cita conversas pelo id, mas nenhum comando mostra uma conversa por roteiro. Por enquanto, consulte o banco.
- O exemplo de GitHub Actions ainda não rodou no GitHub.
- Nenhuma API paga foi testada, e o Crivo não fornece preços. Para usar uma, informe o arquivo de preços e defina um `--teto`; o Crivo exige o arquivo, mas não obriga a definir o teto.
- A marca de simulador inválido deixa passar erros do cliente.
- O modo simulado prova que a plataforma funciona. Ele não mede a qualidade de um LLM.
- O repositório usa só dados fictícios.
- Testado no Windows 11 e em Linux x86-64, em um contêiner Debian. O macOS ainda não foi verificado.

## Planejado, ainda não existe

- Cliente por LLM confiável o bastante para comparar versões
- Juiz LLM calibrado com rótulos humanos; o painel já guarda os rótulos, e nada os usa ainda

## Fontes

Consultadas em 2026-12-23:

- Ollama: [compatibilidade com a API da OpenAI](https://docs.ollama.com/api/openai-compatibility), [tamanho do contexto](https://docs.ollama.com/context-length) e [saída estruturada](https://docs.ollama.com/capabilities/structured-outputs)
- OpenAI: [referência da API de chat](https://developers.openai.com/api/reference/resources/chat)

## Projetos na mesma área

MLflow, promptfoo e DeepEval também trabalham com avaliação de aplicações com LLM. Vale conhecer.

## Licença

[MIT](LICENSE)
