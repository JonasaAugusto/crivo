# Crivo

O Crivo testa bots de atendimento com clientes simulados. Você descreve um cliente em YAML, ele conversa com o seu agente, e cada critério recebe PASSOU ou FALHOU com a evidência. O objetivo é responder se a versão nova de um bot está melhor ou pior que a anterior; hoje ele já roda as duas versões lado a lado, mas o veredito ainda não existe. O nome é provisório.

## O que funciona hoje

- Cliente simulado por roteiro, sem LLM: a mesma semente produz as mesmas falas.
- Cliente simulado por LLM, experimental, testado só com um modelo local no Ollama.
- Agente testado: uma função Python, um serviço HTTP ou uma API de chat compatível com a da OpenAI.
- Critérios verificados por código: estado final, chamada de ferramenta e texto.
- Uma lanchonete fictícia com vinte cenários em português.
- Até 16 conversas ao mesmo tempo, com tempo limite por resposta do agente.
- Duas versões do agente na mesma execução, com os mesmos cenários.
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

Se você já usava uma versão anterior, rode `uv run crivo banco migrar` de novo depois de atualizar. As execuções antigas continuam no banco, mas as que ficaram incompletas não podem ser retomadas.

Trecho da saída:

```text
Execução: 2a97b7b7-359a-43f4-b177-8a6bcbbb0001
...
muda-de-ideia (versão 1), encerramento: satisfeito
  PASSOU itens-certos
  PASSOU status-confirmado
  PASSOU total-certo
  PASSOU tirou-o-x-salada
...
Execução 2a97b7b7-359a-43f4-b177-8a6bcbbb0001
Estado: concluída
Conversas: 20 de 20
Gasto contabilizado: não informado; sem teto

Agente: crivo.demo.lanchonete:responder
  Critérios: 79 passaram, 0 falharam, 0 não avaliáveis
  Agente (modelo não informado): 115 chamadas
    custo não informado
    tokens não informados
    latência: mediana menos de 1 ms, p95 16 ms
  Cliente simulado (roteiro, sem LLM): 135 chamadas

Modo simulado: verifica a plataforma, não mede qualidade de LLM.
```

As conversas aparecem na ordem em que terminam. O que o agente não informa aparece como "não informado", nunca como zero.

| Comando | O que faz |
|---|---|
| `crivo validar [CAMINHO]` | confere os cenários, sem banco |
| `crivo banco migrar` | cria ou atualiza as tabelas |
| `crivo rodar [CAMINHO] [OPÇÕES]` | conversa, avalia e grava |
| `crivo retomar EXECUCAO [OPÇÕES]` | faz as conversas que faltam em uma execução parada |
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

`retomar` aceita `--concorrencia`, `--teto`, `--max-entrada` e `--max-saida`.

| Código de saída | Quando |
|---|---|
| 0 | a execução terminou, mesmo com critérios reprovados |
| 2 | erro de uso, cenário, agente ou banco, ou pausa por teto |
| 130 | interrompida com Ctrl+C |

Como critérios reprovados não mudam o código, o comando ainda não serve para reprovar um CI.

## Parar e retomar

O id da execução aparece antes da primeira conversa. Ao apertar Ctrl+C, o Crivo encerra os agentes, grava como a execução parou e mostra como continuar:

```text
Interrompendo... Repita para sair na hora.
Interrompido. Conversas concluídas: 7 de 20.
Para continuar:
  crivo retomar dc8bcc6c-041b-4c99-b855-4d5eb2628d56 --concorrencia 3
```

`retomar` também serve quando o processo é morto à força. As conversas concluídas ficam como estão. A que estava no meio recomeça do zero, e o que ela já gastou continua contando. A retomada usa os cenários gravados no banco, e não os arquivos, mas chama o código atual do agente: rode na mesma pasta e evite mudar o agente no meio.

## Rodar duas versões

```bash
uv run crivo rodar --agente meu_bot_v1:responder --agente-b meu_bot_v2:responder --repeticoes 4
```

As duas versões recebem os mesmos cenários e a mesma semente, com as conversas intercaladas: se a execução parar, sobram pares completos, e não um lado inteiro faltando. O resumo mostra os critérios, o custo e a latência de cada versão. Ele ainda não diz qual é melhor.

## Limitar o gasto

O teto exige um arquivo de preços e o máximo de tokens de uma chamada. [`precos.exemplo.yaml`](precos.exemplo.yaml) traz modelos fictícios; copie e preencha com os seus, porque o Crivo não busca preços.

```bash
uv run crivo rodar --precos precos.exemplo.yaml --modelo modelo-ficticio-pequeno --max-entrada 4000 --max-saida 500 --teto 0,01
```

Antes de cada chamada, o Crivo reserva o pior caso dela. Se ele não couber no teto, a execução pausa:

```text
Estado: pausada por teto
Motivo: O gasto somado ao pior caso da próxima chamada (0.00060000) passa do teto.
Resultado parcial: 0 de 20 conversas
Gasto contabilizado: USD 0,0096 (custo não informado em 16 de 36 chamadas); teto: USD 0,0100
...
Para continuar, troque VALOR por um teto maior:
  crivo retomar 615ec982-dfae-4659-ab39-64e5ff88fc60 --teto VALOR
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

Sem o caminho do cenário, o comando roda os vinte. O modelo também pode ser o agente, com `--agente exemplos/agente-ollama.yaml --tempo-limite 120`.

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
- Só dois LLMs reais foram testados, o `qwen3.5:9b` e o `qwen3:8b`, no Ollama local. Nenhum serve ainda como cliente para comparar versões.
- Nenhuma API paga foi testada, e o Crivo não fornece preços. Para usar uma, informe o arquivo de preços e defina um `--teto`; o Crivo exige o arquivo, mas não obriga a definir o teto.
- A marca de simulador inválido deixa passar erros do cliente.
- O modo simulado prova que a plataforma funciona. Ele não mede a qualidade de um LLM.
- Vinte cenários, com uma conversa cada, não sustentam conclusão estatística.
- O repositório usa só dados fictícios.
- Testado no Windows 11 e em Linux x86-64, em um contêiner Debian. O macOS ainda não foi verificado.

## Planejado, ainda não existe

- Cliente por LLM confiável o bastante para comparar versões
- Veredito de qual versão é melhor, e reprovação no CI
- Painel e juiz LLM calibrado com rótulos humanos

## Fontes

Consultadas em 2026-12-23:

- Ollama: [compatibilidade com a API da OpenAI](https://docs.ollama.com/api/openai-compatibility), [tamanho do contexto](https://docs.ollama.com/context-length) e [saída estruturada](https://docs.ollama.com/capabilities/structured-outputs)
- OpenAI: [referência da API de chat](https://developers.openai.com/api/reference/resources/chat)

## Projetos na mesma área

MLflow, promptfoo e DeepEval também trabalham com avaliação de aplicações com LLM. Vale conhecer.

## Licença

[MIT](LICENSE)
