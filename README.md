# Crivo

O Crivo testa bots de atendimento com clientes simulados. Você descreve um cliente em YAML, ele conversa com o seu agente, e cada critério recebe PASSOU ou FALHOU com a evidência. O objetivo é responder se a versão nova de um bot está melhor ou pior que a anterior; a comparação ainda não existe. O nome é provisório.

## O que funciona hoje

- Cliente simulado por roteiro, sem LLM: a mesma semente produz as mesmas falas.
- Agente testado: uma função Python, comum ou `async`.
- Critérios verificados por código: estado final, chamada de ferramenta e texto.
- Uma lanchonete fictícia com cinco cenários em português.
- Execuções, conversas e versões dos cenários gravadas no PostgreSQL. Editar um cenário cria uma versão nova, e a execução antiga continua ligada à original.

Não precisa de chave de API nem de GPU.

## Como rodar

Você precisa do [uv](https://docs.astral.sh/uv/) e do Docker com Compose. O projeto usa Python 3.12, que o uv baixa se faltar. Na raiz do repositório:

```bash
cp .env.example .env
docker compose up -d --wait
uv sync --locked
uv run crivo banco migrar
uv run crivo rodar
```

O PostgreSQL fica em `127.0.0.1:55432`, para não disputar a porta 5432.

Trecho da saída:

```text
muda-de-ideia (versão 1), encerramento: satisfeito
  PASSOU itens-certos
  PASSOU status-confirmado
  PASSOU total-certo
  PASSOU tirou-o-x-salada
...
Conversas: 5. Critérios que passaram: 23. Critérios que falharam: 0.
Execução: 33b7afce-5520-46d4-9a14-f99cee8d1630
Modo simulado: verifica a plataforma, não mede qualidade de LLM.
```

| Comando | O que faz |
|---|---|
| `crivo validar [CAMINHO]` | confere os cenários, sem banco |
| `crivo banco migrar` | cria ou atualiza as tabelas |
| `crivo rodar [CAMINHO] [--agente MODULO:FUNCAO] [--semente N] [--rotulo TEXTO]` | conversa, avalia e grava |

Sem opções, `rodar` usa `cenarios/lanchonete`, a lanchonete fictícia e a semente 42.

O comando sai com código 0 quando a execução termina, mesmo com critérios reprovados, e com 2 em erro de uso, cenário, agente ou banco. Por isso ele ainda não serve para reprovar um CI.

## Testar o seu agente

Crie `meu_agente.py` na pasta em que você chama o comando:

```python
from crivo.contratos import ChamadaFerramenta, RespostaAgente


def responder(mensagem, contexto):
    # contexto.estado é um dicionário que dura a conversa e vira o estado final.
    contexto.estado["mensagens"] = contexto.estado.get("mensagens", 0) + 1
    if "oi" in mensagem.lower():
        return "Olá! Mais alguma coisa?"
    return RespostaAgente("Pedido confirmado!", (ChamadaFerramenta("confirmar_pedido", {}),))
```

```bash
uv run crivo rodar --agente meu_agente:responder
```

Esse exemplo reprova em vários critérios, como esperado. `contexto` também traz `historico`, `semente` e `conversa_id`. O estado precisa caber em JSON; NaN e infinito são gravados como `{"$numero_nao_finito": "NaN"}`.

O código do agente roda com as suas permissões. Só use agentes em que você confia.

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

Um campo errado é recusado antes de criar a execução, com o arquivo e o campo na mensagem. Cada arquivo pode ter até 128 KiB.

## Consultar no banco

```bash
docker compose exec postgres psql -U crivo -d crivo
```

Troque o id pelo que `crivo rodar` mostrou:

```sql
SELECT v.cenario_id,
       v.numero AS versao,
       c.encerramento,
       c.estado_final -> 'pedido' AS pedido,
       string_agg(t.papel || ': ' || t.texto, E'\n' ORDER BY t.ordem) AS transcricao
FROM conversa c
JOIN cenario_versao v ON v.id = c.cenario_versao_id
JOIN turno t ON t.conversa_id = c.id
WHERE c.execucao_id = '00000000-0000-0000-0000-000000000000'
GROUP BY c.id, v.id
ORDER BY c.ordem;
```

O conteúdo completo do cenário usado está em `cenario_versao.conteudo`, e os vereditos, em `veredito`.

## Testes

```bash
uv run pytest -m "not banco"   # sem PostgreSQL
uv run pytest                  # tudo; exige o banco ligado
```

Os testes de banco criam bancos temporários e apagam só os que criaram.

## Limites

- As conversas rodam em sequência. Uma execução interrompida não é retomada e, se o processo for morto à força, continua como `rodando` no banco.
- O agente é código local, sem isolamento e sem tempo limite: se ele travar, o Crivo espera.
- O modo simulado prova que a plataforma funciona. Ele não mede a qualidade de um LLM.
- Cinco cenários não sustentam conclusão estatística.
- O repositório usa só dados fictícios.
- Testado no Windows 11. Linux e macOS ainda não foram verificados.

## Planejado, ainda não existe

- Execução paralela, retomada e teto de custo
- Clientes simulados por LLM e agentes por HTTP
- Comparação entre versões e reprovação no CI
- Painel e juiz LLM calibrado com rótulos humanos

## Projetos na mesma área

MLflow, promptfoo e DeepEval também trabalham com avaliação de aplicações com LLM. Vale conhecer.

## Licença

[MIT](LICENSE)
