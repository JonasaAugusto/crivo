# Crivo

O Crivo vai testar bots de atendimento com clientes simulados e comparar versões: a nova está melhor ou pior que a anterior? O nome é provisório.

## Estado atual

Em desenvolvimento. Por enquanto só existe a base do projeto. Ainda não dá para rodar uma conversa nem comparar versões.

## Instalar e testar

Você precisa do [uv](https://docs.astral.sh/uv/). O projeto usa Python 3.12.

```bash
uv sync --locked
uv run pytest -m "not banco"
```

Esses testes não precisam de banco, chave de API nem GPU.

## Limites

- O modo simulado, quando estiver pronto, vai servir para provar que a plataforma funciona. Ele não mede a qualidade de um LLM.
- O repositório usa só dados fictícios.

## Projetos na mesma área

MLflow, promptfoo e DeepEval também trabalham com avaliação de aplicações com LLM. Vale conhecer.

## Licença

[MIT](LICENSE)
